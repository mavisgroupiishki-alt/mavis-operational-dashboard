import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

const source = readFileSync(new URL("../app/static/app.js", import.meta.url), "utf8");
const styles = readFileSync(new URL("../app/static/styles.css", import.meta.url), "utf8");
const match = source.match(/function preserveSalesDetails\(previous,nextSales,key\)\{[\s\S]*?\n\}(?=\nfunction salesDetailsNeedRefresh)/);
const freshnessMatch = source.match(/function salesDetailsNeedRefresh\(sales,snapshotUpdatedAt\)\{[\s\S]*?\n\}/);
const totalConversionMatch = source.match(/function rnpTotalDealToSaleRate\(c,p,t\)\{[\s\S]*?\n\}/);
const cleanRevenueMatch = source.match(/function rnpCleanRevenue\(filter=\{\}\)\{[\s\S]*?\n\}/);
const incomingRevenueMatch = source.match(/function rnpIncomingRevenue\(filter=\{\}\)\{[\s\S]*?\n\}/);
const managerTableMatch = source.match(/function salesOperationalManagerTable\(\)\{[\s\S]*?\n\}/);
const managersMatch = source.match(/function managers\(\)\{[\s\S]*?\n\}/);
const financeDrillMatch = source.match(/function openFinanceDrill\(kind,group="",week="",period=""\)\{[\s\S]*?\n\}/);
const temporaryAllocationMatch = source.match(/function rnpTemporaryAllocation\(group\)\{[\s\S]*?\n\}/);

test("deal drilldowns look like the surrounding amounts and retain keyboard focus", () => {
  assert.match(styles, /\.table-drill-link\s*\{[^}]*background\s*:\s*(?:none|transparent)[^}]*\}/);
  assert.match(styles, /\.table-drill-link\s*\{[^}]*border\s*:\s*(?:0|none)[^}]*\}/);
  assert.match(styles, /\.table-drill-link:focus-visible\s*\{/);
  assert.match(source, /class="table-drill-link" data-finance-drill="clean"/);
});

test("temporary allocation reconciles the displayed totals to the cent without modifying deal amounts", () => {
  assert.ok(temporaryAllocationMatch);
  const amounts = {cold:3260, incoming:8294, repeat:43965};
  const context = {state:{clean_revenue:{status:"online",value:63929.88,deal_revenue_available:true,deal_revenue_rows:[]}},
    RNP_GROUPS:[{key:"cold"},{key:"incoming"},{key:"repeat"}], usesDealAmountRevenue:()=>false,
    rnpCleanRevenue:({group})=>({total:amounts[group]})};
  vm.createContext(context);
  vm.runInContext(`${temporaryAllocationMatch[0]};globalThis.allocate=rnpTemporaryAllocation;`, context);
  const groups = ["cold", "incoming", "repeat"];
  assert.deepEqual(groups.map(group=>context.allocate(group)), [2803.63, 2803.63, 2803.62]);
  assert.equal(groups.reduce((sum,group)=>sum+Math.round((amounts[group]+context.allocate(group))*100),0), 6392988);
  context.state.clean_revenue.value = 55518.99;
  assert.deepEqual(groups.map(group=>context.allocate(group)), [-0.01, 0, 0]);
  context.state.clean_revenue.status = "unavailable";
  assert.equal(context.allocate("cold"),0);
});

test("sales block revenue opens exactly its linked deal rows for the selected period", () => {
  assert.ok(financeDrillMatch);
  const elements = new Map();
  const context = {
    state: {clean_revenue: {deal_revenue_rows: [
      {deal_id:"1",deal_title:"Текущая",group:"cold",period_type:"current",clean_revenue:3260},
      {deal_id:"2",deal_title:"Хвост",group:"cold",period_type:"previous",clean_revenue:400},
      {deal_id:"3",deal_title:"Другой блок",group:"other",period_type:"current",clean_revenue:50},
    ], payment_revenue_rows: []}},
    RNP_GROUPS: [{key:"cold"},{key:"other"}], rnpWeekRanges: () => [],
    $: selector => {if (!elements.has(selector)) elements.set(selector, {showModal(){}}); return elements.get(selector);},
    renderDrillRows: () => {}, setDrillAction: () => {}, drillMeta: null, drillRows: [], drillOffset: 0, drillTotal: 0,
  };
  vm.createContext(context);
  vm.runInContext(`${financeDrillMatch[0]};globalThis.openFinanceDrill=openFinanceDrill;`, context);
  context.openFinanceDrill("clean", "cold", "", "current");
  assert.deepEqual(Array.from(context.drillRows, row => row.deal_id), ["1"]);
  context.openFinanceDrill("clean", "cold", "", "previous");
  assert.deepEqual(Array.from(context.drillRows, row => row.deal_id), ["2"]);
  context.openFinanceDrill("clean", "cold");
  assert.deepEqual(Array.from(context.drillRows, row => row.deal_id), ["1", "2"]);
  assert.equal(context.drillRows.reduce((sum, row) => sum + row.amount, 0), 3660);
});

test("sales page does not display the revenue reconciliation block", () => {
  assert.doesNotMatch(source, /salesCleanRevenueReconciliation|Сверка чистой выручки/);
});

test("loaded sales details are refreshed when the snapshot revision changes", () => {
  assert.ok(freshnessMatch, "salesDetailsNeedRefresh must exist");
  const context = {};
  vm.createContext(context);
  vm.runInContext(`${freshnessMatch[0]};globalThis.salesDetailsNeedRefresh=salesDetailsNeedRefresh;`, context);
  assert.equal(context.salesDetailsNeedRefresh({ details_loaded: true, details_revision: "old" }, "new"), true);
  assert.equal(context.salesDetailsNeedRefresh({ details_loaded: true, details_revision: "new" }, "new"), false);
  assert.equal(context.salesDetailsNeedRefresh({ details_loaded: false }, "new"), false);
});

test("total conversion with tail is calculated from the two visible cohorts", () => {
  assert.ok(totalConversionMatch, "rnpTotalDealToSaleRate must exist");
  const context = {};
  vm.createContext(context);
  vm.runInContext(`${totalConversionMatch[0]};globalThis.rnpTotalDealToSaleRate=rnpTotalDealToSaleRate;`, context);
  assert.ok(Math.abs(context.rnpTotalDealToSaleRate({ deals: 96, sales: 24 }, { deals: 96, sales: 10 }, { total_deal_to_sale_rate: 0 }) - (34 / 192 * 100)) < 1e-9);
});

test("clean revenue is summed from the linked payment-schedule deals, not allocated by CRM amount", () => {
  assert.ok(cleanRevenueMatch, "rnpCleanRevenue must exist");
  const context = { usesDealAmountRevenue: () => false, state: { clean_revenue: {
    status: "online",
    deal_revenue_available: true,
    deal_revenue_rows: [
      { group: "Холодные продажи", period_type: "current", clean_revenue: 890 },
      { group: "Холодные продажи", period_type: "previous", clean_revenue: 4700 },
      { group: "Входящий трафик продажи", period_type: "current", clean_revenue: 40340 },
    ],
  } } };
  vm.createContext(context);
  vm.runInContext(`${cleanRevenueMatch[0]};globalThis.rnpCleanRevenue=rnpCleanRevenue;`, context);
  assert.deepEqual(
    JSON.parse(JSON.stringify(context.rnpCleanRevenue({ group: "Холодные продажи" }))),
    { current: 890, previous: 4700, total: 5590 },
  );
});

test("employee revenue uses confirmed receipts rather than the CRM deal amount", () => {
  assert.ok(incomingRevenueMatch, "rnpIncomingRevenue must exist");
  const context = { usesDealAmountRevenue: () => false, state: { clean_revenue: {
    status: "online", deal_revenue_available: true,
    deal_revenue_rows: [
      { manager: "Ирина", period_type: "current", bank_confirmed: 800, manual_confirmed: 200, clean_revenue: 700 },
      { manager: "Ирина", period_type: "previous", bank_confirmed: 100, manual_confirmed: 0, clean_revenue: 80 },
      { manager: "Татьяна", period_type: "current", bank_confirmed: 0, manual_confirmed: 0, clean_revenue: 0 },
    ],
  } } };
  context.financeRevenueRows = filter => context.state.clean_revenue.deal_revenue_rows.filter(row => Object.entries(filter).every(([key, value]) => row?.[key] === value));
  vm.createContext(context);
  vm.runInContext(`${incomingRevenueMatch[0]};globalThis.rnpIncomingRevenue=rnpIncomingRevenue;`, context);
  assert.deepEqual(
    JSON.parse(JSON.stringify(context.rnpIncomingRevenue({ manager: "Ирина" }))),
    { current: 1000, previous: 100, total: 1100 },
  );
  assert.equal(context.rnpIncomingRevenue({ manager: "Татьяна" }).total, 0);
});

test("manager table renders when there are sales outside the selected team", () => {
  assert.ok(managerTableMatch, "salesOperationalManagerTable must exist");
  const context = {
    usesDealAmountRevenue: () => false,
    state: { sales: { overall: { total: { metrics: { deals: 3, sales: 2, sales_amount: 300 } } } } },
    managers: () => [{ name: "Ирина", total: { metrics: { deals: 1, sales: 1, sales_amount: 100 } } }],
    salesPeopleByRole: () => ({managers:[{ name: "Ирина", total: { metrics: { deals: 1, sales: 1, sales_amount: 100 } } }],experts:[],all:[{ name: "Ирина", total: { metrics: { deals: 1, sales: 1, sales_amount: 100 } } }]}),
    managerIncomingRevenue: () => 100,
    managerConfirmedDealCount: () => 1,
    rnpIncomingRevenue: () => ({total:100}),
    unallocatedIncomingRevenueRows: () => [{deal_id:"unassigned-1", bank_confirmed: 790, manual_confirmed: 0}],
    esc: x => x,
    tdLink: x => String(x),
    fmt: x => String(x),
    money: x => String(x),
  };
  vm.createContext(context);
  vm.runInContext(`${managerTableMatch[0]};globalThis.salesOperationalManagerTable=salesOperationalManagerTable;`, context);
  const markup = context.salesOperationalManagerTable();
  assert.match(markup, /Оплаты без ответственного/);
  assert.ok(markup.indexOf("Отдел продаж") < markup.indexOf("Оплаты без ответственного"));
  assert.ok(markup.indexOf("Оплаты без ответственного") < markup.indexOf("Отдел продаж — итого"));
});

test("sales breakdown keeps only eligible managers and experts when finance is unavailable", () => {
  assert.ok(managersMatch, "managers must exist");
  const context = {
    selectedManagers: () => ["Ирина"],
    selectedExperts: () => ["Екатерина"],
    employeeName: value => String(value || "").match(/^\d+$/) ? "" : value,
    financeEmployeeNames: () => null,
    state: {sales: {managers: [
      {name: "Ирина", total: {metrics: {sales: 1}}},
      {name: "Екатерина", total: {metrics: {sales: 2}}},
      {name: "Без продаж", total: {metrics: {sales: 0}}},
    ]}},
  };
  vm.createContext(context);
  vm.runInContext(`${managersMatch[0]};globalThis.managers=managers;`, context);
  assert.deepEqual(Array.from(context.managers(), row => row.name), ["Ирина", "Екатерина"]);
});

test("employee breakdown excludes CRM-only sales and payment rows outside the team roster", () => {
  assert.ok(managersMatch, "managers must exist");
  const context = {
    selectedManagers: () => ["Ирина"],
    selectedExperts: () => ["Екатерина"],
    employeeName: value => String(value || "").match(/^\d+$/) ? "" : value,
    financeEmployeeNames: () => ["Ирина", "Татьяна", "Екатерина"],
    state: {sales: {managers: [
      {name: "Ирина", total: {metrics: {sales: 0}}},
      {name: "Татьяна", total: {metrics: {sales: 1, sales_amount: 1050}}},
      {name: "Екатерина", total: {metrics: {sales: 1, sales_amount: 970}}},
      {name: "2302", total: {metrics: {sales: 1}}},
    ]}},
  };
  vm.createContext(context);
  vm.runInContext(`${managersMatch[0]};globalThis.managers=managers;`, context);
  assert.deepEqual(Array.from(context.managers(), row => row.name), ["Ирина", "Екатерина"]);
});

test("a compact background snapshot retains the loaded sales detail for its period", () => {
  assert.ok(match, "preserveSalesDetails must exist");
  const context = {};
  vm.createContext(context);
  vm.runInContext(`${match[0]};globalThis.preserveSalesDetails=preserveSalesDetails;`, context);

  const preserved = context.preserveSalesDetails(
    { overall: { old: true }, managers: [{ name: "Ирина" }], details_loaded: true, details_key: "2026-09|month|" },
    { overall: { fresh: true } },
    "2026-09|month|",
  );
  assert.equal(preserved.details_loaded, true);
  assert.equal(preserved.details_key, "2026-09|month|");
  assert.equal(preserved.overall.fresh, true);
  assert.deepEqual(preserved.managers, [{ name: "Ирина" }]);
});

test("a compact manager total never erases the loaded manager groups", () => {
  const context = {};
  vm.createContext(context);
  vm.runInContext(`${match[0]};globalThis.preserveSalesDetails=preserveSalesDetails;`, context);

  const preserved = context.preserveSalesDetails(
    {
      managers: [{
        name: "Ирина",
        total: { metrics: { sales_amount: 50000 } },
        groups: [{ name: "Холодные продажи", current: { metrics: { sales: 10 } } }],
      }],
      details_loaded: true,
      details_key: "2026-09|month|",
    },
    { managers: [{ name: "Ирина", total: { metrics: { sales_amount: 54220 } } }] },
    "2026-09|month|",
  );

  assert.equal(preserved.managers[0].total.metrics.sales_amount, 54220);
  assert.equal(preserved.managers[0].groups[0].current.metrics.sales, 10);
});

test("a different period never inherits old sales detail", () => {
  const context = {};
  vm.createContext(context);
  vm.runInContext(`${match[0]};globalThis.preserveSalesDetails=preserveSalesDetails;`, context);

  const fresh = context.preserveSalesDetails(
    { managers: [{ name: "Ирина" }], details_loaded: true, details_key: "2026-09|month|" },
    { overall: { fresh: true } },
    "2026-10|month|",
  );
  assert.equal(fresh.details_loaded, undefined);
  assert.equal(fresh.managers, undefined);
});
