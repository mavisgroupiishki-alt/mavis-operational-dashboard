from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo
from app.metrics import prod_item, F_SERVICE, F_PROD_START, PROD_NORMS, recruitment_field, filter_prod_details
from app import main
from unittest.mock import patch

TZ = ZoneInfo('Europe/Minsk')
START = datetime(2026, 11, 1, tzinfo=TZ)
END = datetime(2026, 12, 1, tzinfo=TZ)
META = {'deal_fields': {'UF_PICK': {'formLabel': 'Нужен ли подбор', 'type': 'enumeration'}}, 'enums': {'UF_PICK': {'12': 'Да', '13': 'Нет'}}}

def row(service='Аттестация', pick='12', stage='C28:WON', created='2026-10-01', close='2026-11-20'):
    return prod_item(SimpleNamespace(portal='https://example.bitrix24.by'), META, {'ID':'1','STAGE_ID':stage,'DATE_CREATE':created,'CLOSEDATE':close,F_PROD_START:'2026-11-01',F_SERVICE:service,'UF_PICK':pick}, TZ, START, END)

def test_calendar_and_recruitment():
    r=row()
    assert r['norm_calendar_days']==50 and r['prod_days']==50
    assert r['norm_days']==45 and r['deviation_days']==5 and r['in_norm'] is False
    assert row(close='2026-11-15')['in_norm'] is True
    assert row(pick='13')['norm_days']==PROD_NORMS['Аттестация']['norm_days']
    assert row(service='СПК')['norm_days']==PROD_NORMS['СПК']['norm_days']
    assert row(service='Аттестация специалиста')['norm_days']==PROD_NORMS['Аттестация специалиста']['norm_days']

def test_success_and_old_cutoff():
    assert row(stage='C28:APOLOGY')['norm_calendar_days'] is None
    assert not row(stage='C28:APOLOGY')['norm_eligible']
    assert not row(created='2026-09-30')['norm_eligible']
    assert row(created='2026-11-20',close='2026-11-20')['norm_calendar_days']==0
    assert recruitment_field(META)=='UF_PICK'
    assert len(filter_prod_details({'closed':[row(),row(stage='C28:APOLOGY')]},'within_norm_pct'))==1

def test_stuck_links_compact():
    d={'production':{'dormant':[{'id':'10','stage':'В работе','url':'https://example.bitrix24.by/crm/deal/details/10/','stuck_reasons':['Нет людей'],'amount':10}]}}
    with patch.object(main.storage,'dormant_baseline',return_value={}):
        result=main._stuck_breakdown('2026-11',d,{})
    assert result['active']['ids']==['10']
    assert result['active']['reasons'][0]['ids']==['10']
    assert result['deals']['10']['url'].endswith('/10/')
    assert main.compact_snapshot_payload({'production':{'stuck_breakdown':result}})['production']['stuck_breakdown']==result
