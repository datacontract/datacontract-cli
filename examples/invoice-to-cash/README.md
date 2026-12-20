# Invoice-to-cash data contract

This local CSV example checks invoice and payment exports before they feed a receivables report or cash forecast. Payment IDs must be unique, each payment must link to an invoice in the same currency, and the source extract must be current within one day of the supplied snapshot date. Comparing against the snapshot date makes the fixture reproducible.

Amounts are positive integers in the invoice currency's minor units. Multiple distinct payments may pay down the same invoice.

From this directory, with the Data Contract CLI's DuckDB extra installed:

```sh
datacontract lint invoice-to-cash.odcs.yaml
datacontract test invoice-to-cash.odcs.yaml
```

The bundled synthetic data passes. To see the contract catch errors, try duplicating a payment ID, changing a payment to refer to a nonexistent invoice, or setting the source extract date on a row two days before its snapshot date.
