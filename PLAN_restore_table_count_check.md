# Plan: fix the table-count check in the DB restore (do later)

Status: **not done**. Written 2026-12-23. No code has been changed for this.

## Problem

After a failed patch run, the automatic restore imports the DB dump and then runs a sanity check.
The check wrongly reports the restore as failed, so the run stops **before** it starts FICServer, ICC,
the agents and `OFSAA_MS1`. The files and the database are restored, but the application stays down.

- Code: `backend/services/restore.py`, function `run_restore`, the block after `Table counts:`
  (search for `far fewer tables present than imported`).
- It counts lines in the impdp log with `grep -c '^. . imported'` and compares that with the number of
  tables present (`OFSATOMIC` + `OFSCONFIG`). It fails when `present < imported * 0.9`.
- `. . imported` lines appear **once per partition and sub-partition**, not once per table, so the
  "imported" number is too high for any schema with partitioned tables.

## Evidence (task b35d55d3, AAI 38681161 run, 2026-12-23)

| Measure | Value |
|---|---|
| `. . imported` lines in `impdp_shell.log` | 5491 |
| Distinct `OWNER.TABLE` names in the same log | **4744** |
| Tables present after the restore (4023 + 770) | **4793** |

4793 present vs 4744 distinct imported: nothing is missing. The check failed because 4793 < 5491 * 0.9.
Result: `[ERROR] DB schema restore failed: table count mismatch after impdp`, app left down.
Other restore output in that run: 25 impdp errors (ORA-39346 character-set warnings and "created with
compilation warnings") and 12 invalid objects after recompile. These are not the cause.

## Plan

1. Count **distinct tables** in the impdp log, not lines. For example, take the `OWNER.TABLE` part of every
   `. . imported "OWNER"."TABLE"[:"PARTITION"]` line and count the unique values:
   `grep -E '^\. \. imported' LOG | sed -E 's/.*"(OFS[A-Z]+)"\."([^"]+)".*/\1.\2/' | sort -u | wc -l`
   (the owner pattern must match the schemas that are restored; read them from the request, do not hard-code).
2. Compare with the tables present: fail only if `present < distinct_imported` (or keep a small tolerance).
   Present may be a little higher than imported (4793 vs 4744 here), which is fine.
3. When the check does fail, log both numbers and the first few missing table names, so the failure is
   debuggable. Optional: list `distinct_imported - present` with a SQL minus query.
4. Make the run's end state clear: if the DB restore passes, always continue to start the services,
   start `OFSAA_MS1` and verify the URL, as the normal restore does.
5. Add unit tests for the counting (partitioned tables counted once, a real shortfall still fails) using a
   sample of `. . imported` lines, including `"OFSATOMIC"."T":"P1"` style partition lines.

## Related things noticed in the same run (separate items)

- The `am` agent crashes with a segfault at start-up now and then (15 times since 27 Nov in `dmesg`), so
  ROUTER, AM and MESSAGE sometimes do not come up after a restart. This is in Oracle's binary, not in the app.
- 12 invalid objects remained after recompiling the restored schemas; it is not known whether the same
  objects were invalid before the patch.
