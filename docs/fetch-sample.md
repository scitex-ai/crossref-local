# Search the Gaia BH3 sample offline

Install the PostgreSQL 16+ server tools on Unix and run as your ordinary user.
The sample uses the C.UTF-8 or en_US.UTF-8 system locale. No database service
setup is needed.

```bash
pip install crossref-local
crossref-local fetch-sample --dry-run
crossref-local fetch-sample --to ./astronomy
```

The command uses about 0.5 MB from the public Crossref REST API and loads 10
astronomy papers selected on 2027-01-01. Its bibliographic fields and reference
DOIs are [freely reusable](https://www.crossref.org/documentation/retrieve-metadata/rest-api/rest-api-metadata-license-information/).
Each abstract has a CC BY 3.0 or 4.0 license recorded with the work.
Crossref can update the metadata. The command reports a change and continues,
or reports a missing DOI and stops. It uses a private PostgreSQL database in
the chosen folder. Use `--yes` in scripts. Repeat the same command if a load
is interrupted. A different sample requires a new empty folder.

Copy the search printed after the load. It points the normal
`crossref-local search` command at the private store. The search can run
offline. In Python, `crossref_local.fetch_sample(to=None)` starts the download
and returns the sample folder. Its `sample.json` records the sample date,
digest and local DSN. Set `SCITEX_STORE_DSN` to that DSN and
`CROSSREF_LOCAL_MODE=db` before querying in a fresh Python process.

PostgreSQL stays running on a private Unix socket after a successful load.
For lifecycle commands, use the `pg_ctl` path in `sample.json`.

```bash
pg_ctl -D ./astronomy/postgres -m fast stop
pg_ctl -D ./astronomy/postgres -l ./astronomy/postgres.log -w start
```

If the socket directory was cleared on reboot, recreate the directory
named by the DSN’s `host` parameter with permissions `0700` before starting.
