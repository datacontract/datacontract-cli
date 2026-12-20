# Invoice-to-cash data contract

This local CSV example checks invoice and payment exports before they feed a receivables report or cash forecast. Payment IDs must be unique, each payment must link to an invoice in the same currency, and each invoice row's `source_extract_on` must be its `snapshot_on` date or the day before. That last check compares two columns of the same row, so the bundled data passes on any day. It does not check how old the export is: for that, add a `freshness` entry to the contract's `slaProperties` on the extract date column, which `datacontract test` compares with the current time.

Amounts are positive integers in the invoice currency's minor units. Multiple distinct payments may pay down the same invoice.

From this directory, with the Data Contract CLI's DuckDB extra installed:

```sh
datacontract lint invoice-to-cash.odcs.yaml
datacontract test invoice-to-cash.odcs.yaml
```

The bundled synthetic data passes. To see the contract catch errors, try duplicating a payment ID, changing a payment to refer to a nonexistent invoice, or setting the source extract date on an invoice row two days before its snapshot date.
