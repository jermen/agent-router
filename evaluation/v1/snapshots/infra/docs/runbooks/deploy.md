# Deploy

1. Merge to `main`. The pipeline lints and validates.
2. Staging: `ansible-playbook -i ansible/inventories/staging/hosts.ini ansible/site.yml`.
3. Chek `https://shop.staging.example.com/healthz`.
4. Production, with a second person watching:
   `ansible-playbook -i ansible/inventories/production/hosts.ini ansible/site.yml`.
5. Watch `WebErrorRateHigh` for 15 minutes.
