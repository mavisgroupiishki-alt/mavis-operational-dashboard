import asyncio,time
from typing import Any,Dict,List,Tuple
from urllib.parse import urlencode,urlparse
import httpx

class BitrixError(RuntimeError): pass

def flatten(params):
    out=[]
    def add(prefix,v):
        if v is None:return
        if isinstance(v,dict):
            for k,x in v.items(): add(f"{prefix}[{k}]",x)
        elif isinstance(v,(list,tuple)):
            for x in v: out.append((f"{prefix}[]",str(x)))
        else: out.append((prefix,str(v)))
    for k,v in (params or {}).items(): add(k,v)
    return out

class BitrixClient:
    def __init__(self,webhook):
        self.webhook=webhook.rstrip("/")+"/"
        self.client=httpx.AsyncClient(timeout=50)
        self.sem=asyncio.Semaphore(8)
        self._meta=None; self._meta_at=0
        self._product_cache={}
        self._product_cache_ttl=900
    @property
    def portal(self):
        p=urlparse(self.webhook)
        return f"{p.scheme}://{p.netloc}"
    async def close(self): await self.client.aclose()
    async def call(self,method,params=None):
        if not self.webhook.startswith("http"): raise BitrixError("BITRIX_WEBHOOK не задан")
        body=urlencode(flatten(params or {})).encode()
        async with self.sem:
            r=await self.client.post(self.webhook+method+".json",content=body,
                headers={"Content-Type":"application/x-www-form-urlencoded; charset=utf-8"})
        try: p=r.json()
        except: raise BitrixError(f"{method}: HTTP {r.status_code}, не JSON")
        if r.status_code>=400 or p.get("error"):
            raise BitrixError(f"{method}: {p.get('error_description') or p.get('error') or r.status_code}")
        return p
    async def list_all(self,method,params=None,limit=None):
        start=0; items=[]; params=dict(params or {})
        while True:
            q=dict(params); q["start"]=start
            p=await self.call(method,q); result=p.get("result")
            if isinstance(result,list): batch=result
            elif isinstance(result,dict) and isinstance(result.get("items"),list): batch=result["items"]
            elif isinstance(result,dict) and isinstance(result.get("tasks"),list): batch=result["tasks"]
            elif isinstance(result,dict) and isinstance(result.get("productRows"),list): batch=result["productRows"]
            else:return result
            items.extend(batch)
            if limit and len(items)>=limit:return items[:limit]
            if p.get("next") is None:break
            start=int(p["next"])
        return items
    async def deal_list(self,flt,select):
        return await self.list_all("crm.deal.list",{"order":{"ID":"ASC"},"filter":flt,"select":select})
    async def lead_list(self,flt,select):
        return await self.list_all("crm.lead.list",{"order":{"ID":"ASC"},"filter":flt,"select":select})
    async def tasks_for_group(self,group_id,created_from,created_to):
        """Load the NPS project and apply its date/status rules locally.

        Bitrix installations differ in support for task date/status filters.
        Asking only for the project prevents those server-side filters from
        silently dropping completed tasks before NPS is calculated.
        """
        params={
            "order":{"CREATED_DATE":"DESC","ID":"DESC"},
            "filter":{"GROUP_ID":int(group_id)},
            "select":["ID","TITLE","DESCRIPTION","STATUS","GROUP_ID","CREATED_DATE","CLOSED_DATE","UF_CRM_TASK_DEAL","UF_CRM_TASK","UF_AUTO_213716165780","UF_AUTO_394851584352"],
        }
        rows=await self.list_all("tasks.task.list",params,limit=1000)
        if rows:
            return rows
        # Some portals silently return an empty page for GROUP_ID.  Fall back
        # to a bounded recent task list and verify the project locally.
        fallback={**params,"filter":{}}
        rows=await self.list_all("tasks.task.list",fallback,limit=1000)
        return [
            row for row in rows or []
            if str(row.get("GROUP_ID") or row.get("groupId") or "") == str(group_id)
        ]
    async def acts_tasks_for_month(self, group_id, month):
        """Load all tasks of the Acts project; month filtering is verified locally."""
        rows = await self.list_all("tasks.task.list", {
            "order": {"ID": "ASC"},
            "filter": {"GROUP_ID": int(group_id), ">=CREATED_DATE": f"{month}-01"},
            "select": ["ID", "TITLE", "GROUP_ID", "STAGE_ID", "CREATED_BY", "RESPONSIBLE_ID", "CREATED_DATE", "CHAT_ID", "UF_CRM_TASK_DEAL", "UF_CRM_TASK", "UF_TASK_WEBDAV_FILES"],
        }, limit=5000)
        return [
            row for row in rows or []
            if str(row.get("GROUP_ID") or row.get("groupId") or group_id) == str(group_id)
        ]
    async def tasks_for_responsible(self, user_id, limit=200):
        """Load one employee's task list. Filtering to active states happens locally.

        Bitrix installations differ in which task status filters they accept, so
        asking by responsible user and applying the deterministic status rule
        after retrieval is safer than silently omitting a live task.
        """
        return await self.list_all("tasks.task.list",{
            "order":{"DEADLINE":"ASC","ID":"DESC"},
            "filter":{"RESPONSIBLE_ID":int(user_id)},
            "select":["ID","TITLE","STATUS","REAL_STATUS","DEADLINE","CREATED_DATE","PRIORITY","GROUP_ID","GROUP_NAME","RESPONSIBLE_ID","UF_CRM_TASK_DEAL","UF_CRM_TASK"],
        }, limit=limit)
    async def product_rows(self,deal_id):
        try:
            p=await self.call("crm.item.productrow.list",{"filter":{"=ownerType":"D","=ownerId":int(deal_id)}})
            r=p.get("result",{})
            if isinstance(r,dict) and isinstance(r.get("productRows"),list): return r["productRows"]
        except Exception: pass
        p=await self.call("crm.deal.productrows.get",{"id":int(deal_id)})
        return p.get("result",[]) or []
    async def product_rows_many(self,deals):
        """Fast product-row loader: concurrent Bitrix batches + short cache."""
        ids=list(dict.fromkeys(str(d.get("ID")) for d in deals if d.get("ID")))
        if not ids:return {}
        now=time.monotonic();out={};missing=[]
        for did in ids:
            cached=self._product_cache.get(did)
            if cached and now-cached[0] < self._product_cache_ttl:
                out[did]=cached[1]
            else:
                missing.append(did)
        if not missing:return out

        batch_sem=asyncio.Semaphore(4)
        async def load_chunk(chunk):
            chunk_out={}
            cmds={f"d{i}":f"crm.deal.productrows.get?id={did}" for i,did in enumerate(chunk)}
            try:
                async with batch_sem:
                    payload=await self.call("batch",{"halt":0,"cmd":cmds})
                result=(payload.get("result") or {}).get("result") or {}
                errors=(payload.get("result") or {}).get("result_error") or {}
                failed=[]
                for i,did in enumerate(chunk):
                    key=f"d{i}"
                    if key in errors: failed.append(did)
                    else: chunk_out[did]=result.get(key) or []
                if failed:
                    async def one(did):
                        try:return did,await self.product_rows(did)
                        except:return did,[]
                    chunk_out.update(dict(await asyncio.gather(*(one(x) for x in failed))))
            except Exception:
                async def one(did):
                    try:return did,await self.product_rows(did)
                    except:return did,[]
                chunk_out.update(dict(await asyncio.gather(*(one(x) for x in chunk))))
            return chunk_out

        chunks=[missing[i:i+50] for i in range(0,len(missing),50)]
        results=await asyncio.gather(*(load_chunk(c) for c in chunks))
        cache_now=time.monotonic()
        for block in results:
            out.update(block)
        # In some Bitrix installations product rows contain only PRODUCT_ID.
        # Resolve those IDs before the dashboard classifies sales: a numeric ID
        # must never become an artificial «Не определено» product category.
        await self._fill_missing_product_names(out)
        for did, rows in out.items():
            self._product_cache[did]=(cache_now,rows)
        if len(self._product_cache)>6000:
            cutoff=cache_now-self._product_cache_ttl
            self._product_cache={k:v for k,v in self._product_cache.items() if v[0]>=cutoff}
        return out

    @staticmethod
    def _product_name(row):
        if not isinstance(row,dict): return ""
        product=row.get("PRODUCT")
        nested=product.get("NAME") if isinstance(product,dict) else ""
        return str(row.get("productName") or row.get("PRODUCT_NAME") or row.get("NAME") or nested or "").strip()

    async def _fill_missing_product_names(self, rows_by_deal):
        """Hydrate catalogue titles when a product-row response has only an ID."""
        missing_ids=[]
        for rows in rows_by_deal.values():
            for row in rows if isinstance(rows,list) else []:
                if not isinstance(row,dict) or self._product_name(row): continue
                product_id=str(row.get("PRODUCT_ID") or row.get("productId") or "").strip()
                if product_id.isdigit() and product_id not in missing_ids: missing_ids.append(product_id)
        if not missing_ids:return

        names={}
        for offset in range(0,len(missing_ids),50):
            chunk=missing_ids[offset:offset+50]
            commands={f"p{i}":f"crm.product.get?id={product_id}" for i,product_id in enumerate(chunk)}
            try:
                payload=await self.call("batch",{"halt":0,"cmd":commands})
                result=(payload.get("result") or {}).get("result") or {}
                for i,product_id in enumerate(chunk):
                    product=result.get(f"p{i}")
                    if isinstance(product,dict):
                        name=str(product.get("NAME") or product.get("name") or "").strip()
                        if name:names[product_id]=name
            except Exception:
                # Product rows are still useful without catalogue hydration;
                # do not make the whole dashboard fail due to one lookup.
                continue

        if not names:return
        for deal_id, rows in list(rows_by_deal.items()):
            hydrated=[]
            for row in rows if isinstance(rows,list) else []:
                if not isinstance(row,dict):
                    hydrated.append(row)
                    continue
                product_id=str(row.get("PRODUCT_ID") or row.get("productId") or "").strip()
                name=names.get(product_id)
                hydrated.append({**row,"PRODUCT_NAME":name} if name and not self._product_name(row) else row)
            rows_by_deal[deal_id]=hydrated
    async def meta(self,force=False):
        if self._meta and not force and time.monotonic()-self._meta_at<600:return self._meta
        active_users,inactive_users,statuses,df,lf=await asyncio.gather(
            # Bitrix REST expects Y/N here. Python booleans are encoded as
            # True/False and silently omit most dismissed employees.
            self.list_all("user.get",{"FILTER":{"ACTIVE":"Y"}}),
            # Historical production reports must keep the names of employees
            # who have since been dismissed.  Restricting the directory to
            # active people made those records impossible to add or display.
            self.list_all("user.get",{"FILTER":{"ACTIVE":"N"}}),
            self.list_all("crm.status.list",{"order":{"SORT":"ASC"}}),
            self.call("crm.deal.fields"),
            self.call("crm.lead.fields"))
        um={}
        user_options=[]
        for active, rows in ((True, active_users or []), (False, inactive_users or [])):
            for u in rows:
                n=" ".join(x for x in [u.get("NAME"),u.get("LAST_NAME")] if x).strip()
                user_id=str(u.get("ID") or "")
                name=n or f"ID {user_id}"
                if user_id:
                    um[user_id]=name
                    user_options.append({"id":user_id,"name":name,"active":active})
        sm={}; sources={}; status_by_entity={}
        for s in statuses or []:
            sid=str(s.get("STATUS_ID")); ent=str(s.get("ENTITY_ID") or "")
            sm[sid]=s.get("NAME") or sid
            status_by_entity.setdefault(ent,{})[sid]=s.get("NAME") or sid
            if ent=="SOURCE": sources[sid]=s.get("NAME") or sid
        enums={}
        deal_fields=(df.get("result") or {})
        for code,m in deal_fields.items():
            if isinstance(m,dict) and m.get("items"):
                enums[code]={str(i.get("ID")):i.get("VALUE") for i in m["items"]}
        self._meta={"users":um,"user_options":sorted(user_options,key=lambda row:(not row["active"],row["name"].casefold())),"statuses":sm,"status_by_entity":status_by_entity,"sources":sources,"enums":enums,
                    "deal_fields":deal_fields,"lead_fields":lf.get("result") or {}}
        self._meta_at=time.monotonic()
        return self._meta
