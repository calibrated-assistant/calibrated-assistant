"""Money and commerce tools (toolkit batch 2, Allan's request 28 Dec 2026).

Merchant data is confidential: everything here runs locally on files Allan gives, makes no network call, writes only
where it is told, and never publishes. Money is decimal.Decimal, never float, so a report adds up to the cent.

* tables     read / write CSV and Excel, reconcile two tables by key and amount
* leak       cash leak: COD not remitted, short remittance, duplicate shipping, failed-delivery fees, refunds without
             restock, refunds above the order, prepaid orders never captured
* margin     supplier invoices vs the agreed price, and SKUs that sell at a loss or under the minimum margin
* reorder    sales + stock + lead time -> what to order now, ranked by the gross profit a stock-out would lose
* invoice    line items from a text PDF, with sum checks a person can review
"""
