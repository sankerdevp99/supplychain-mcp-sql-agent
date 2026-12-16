# Failures

## one_shot / H01 (hard)

**Q:** How many inbound shipments did each carrier handle? Return the carrier name and the number of shipments, with one row per carrier.

```sql
SELECT carrier, COUNT(*) FROM shipments GROUP BY carrier
```

mismatch: gold 5 rows [['BLUEDART', 102], ['DELHIVERY', 91], ['DTDC', 86]] vs pred 13 rows [['BLUEDART', 32], ['BlueDart', 35], ['Bluedart ', 35]]

## one_shot / H02 (hard)

**Q:** What is the on-time delivery rate of each carrier? Return one row per carrier with the rate as a percentage (0-100).

```sql
SELECT s.carrier, 100.0 * SUM(CASE WHEN s.delivered_date <= po.promised_date THEN 1 ELSE 0 END) / COUNT(*) AS on_time_delivery_rate FROM shipments s JOIN purchase_orders po ON s.po_id = po.po_id WHERE s.status = 'DELIVERED' GROUP BY s.carrier
```

mismatch: gold 5 rows [['BLUEDART', 49.438202247191015], ['DELHIVERY', 53.75], ['DTDC', 49.27536231884058]] vs pred 13 rows [['BLUEDART', 57.142857142857146], ['BlueDart', 53.333333333333336], ['Bluedart ', 38.70967741935484]]
