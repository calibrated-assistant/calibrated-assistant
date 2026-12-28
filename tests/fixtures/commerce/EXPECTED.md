Synthetic test data (no real merchant). Known result, computed by hand:

| leak | order | amount |
|---|---|---|
| cod_not_remitted | A2 | 150 |
| cod_short | A3 | 50 (300 - 250) |
| prepaid_not_captured | A6 | 90 |
| prepaid_not_captured | A7 | 50 (250 - 200) |
| duplicate_shipping | A9 | 20 |
| failed_delivery_fee | A4 | 25 |
| refund_above_order | A10 | 30 (130 - 100) |
| refund_no_restock | A11 | 95 |
| **total** | | **510** |

Traps that must NOT be reported: A8 (cancelled COD), A12 (returned and restocked), A1/A5 (paid in full).
