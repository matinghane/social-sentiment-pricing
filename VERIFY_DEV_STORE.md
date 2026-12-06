# Dev-store sync check

This checks the trial on a Shopify dev store you own. It does not use Railway or Massa's app.

## What you need

Export these in the shell. Do not commit them.

- `SHOPIFY_SHOP_DOMAIN` — the `*.myshopify.com` host
- `SHOPIFY_ACCESS_TOKEN` — an Admin API token for that store, with `read_products`
- `INTEGRATION_ID` — the UUID of that store's row in `integrations`

`DATABASE_URL`, `ENCRYPTION_KEY`, and `JWT_SECRET_KEY` are read from `backend/.env` when they are not already set. The database must be the one the backend uses, and the integration row must already exist. The script uses the token from the environment for this run. It does not write the token into the database, and it does not print it.

## Run

```sh
./scripts/verify_dev_store.sh
```

## What it checks

1. Sync the store, then compare the number of active product links with the number of products Shopify returned.
2. Sync a second time. The link count stays the same, with one row per Shopify product.
3. Every Shopify product id from that listing has an active link.

The script prints a PASS, FAIL, or BLOCKED line for each check. Exit 0 means all three passed. Exit 1 means a check failed. Exit 2 means the Shopify variables are not set.

Without those variables, the same three checks run in `backend/tests/test_dev_store_sync_checks.py` against a mocked Shopify GraphQL response.
