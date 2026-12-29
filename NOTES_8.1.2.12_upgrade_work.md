# 8.1.2.12 upgrade: work notes

Running log of what was found, changed and run. Newest entries at the bottom.
No passwords or logins are recorded here (they live in `backend/.env`).

## Servers
- 214 = application server (`/u01/OFSAA`, WebLogic 14.1.2.0.0, Java 17 in the domain, Java 11 in the oracle profile)
- 215 = DB server (backups kept in `/u01/ofsaa_backup_archive`)
- 1.250 = docker deploy server (still on old code)

## Patch order and state on 214
Order: 38708811, 37515870, 37529329, 37529337, **38681161 (AAI)**, 39073828 (BD), 39025972 (ECM), 39107415 (SANC, optional), 39694032 (CRR).

Applied: 38708811, 37515870, 37529329 (23 Dec 11:31), 37529337 (23 Dec 12:47).
**AAI 38681161 is not applied** (three failed runs, see below).

## AAI 38681161: failed runs on 23 Dec
| Run | Backup | Failure | Cause | Fix |
|---|---|---|---|---|
| 1 (b35d55d3) | on | `missing WEBSERVER_TYPE/WEBSERVER_VERSION` | the app never filled `params.conf` | new `apply_params_conf` step |
| 2 (7bf6607b) | off | same error | backend still ran old code (started 12:37, edits at 15:40; `--reload` missed the change on the OneDrive path) | restart the backend by hand |
| 3 (96a7e512) | off | `unsupported WEBLOGIC 14.1.2 for Java 11` | installer rule table (`OFS_AAI/scripts/lib/server_profile.sh`) allows 14.1.2 only with Java 17; `~/.profile` sets `JAVA_BIN` to jdk-11 | installer Java override (below) |

Run 3 proved the `params.conf` step works: `[OK] params.conf updated (.../OFS_AAI/params.conf): WEBSERVER_TYPE=WEBLOGIC, WEBSERVER_VERSION=14.1.2`.

Run 1 also showed a restore false alarm (see `PLAN_restore_table_count_check.md`): the table-count check counted partition lines, so the restore was marked failed and the services were not started. Fix deferred.

## Installer Java override (24 Dec)
Problem: the installer reads Java from `JAVA_BIN` and sources `~/.profile` itself (OFSAAIUpdate.sh lines 688/695), so a plain `export JAVA_BIN=...` before it is overwritten.

Change (not yet run on 214):
- `installer.py`: `ensure_java_override` adds a guarded block to the END of `/home/oracle/.profile` once (profile backed up to `.profile.bak_before_java_override_<time>` first). The block does nothing unless `OFSAA_INSTALLER_JAVA_HOME` is set and points at an executable `java`.
- `run_aai_patch_installer` and `run_patch_installer` take `java_home`; when set, they export `OFSAA_INSTALLER_JAVA_HOME` before sourcing the profile and print `Installer Java: JAVA_HOME=... (java version ...)`.
- `schemas/installation.py`: new `installer_java_home`, default `/u01/oracle/Middleware/jdk-17.0.17`, absolute path only, empty = keep the profile's Java.
- `routers/installation.py`: for release 8.1.2.12 and the four patches 38681161, 39073828, 39025972, 39107415 a step "Preparing installer Java" runs before the installer.
- `UpgradeForm.tsx`: new "Installer Java home" input under WEBSERVER_*.
- Tests: 44 pass; the same 5 older tests fail as before (backup_manifest x2, installation_recovery x1, installer_datafile_dir x2). The block was also run in bash against fake Java folders: variable unset keeps Java 11, set switches to Java 17, a missing Java is ignored, sourcing twice is fine.

What this does NOT do: FICServer, ICC, the agents and WebLogic keep starting on whatever the profile says (Java 11 for OFSAA, Java 17 for the domain). Whether OFSAA itself works on Java 17 is untested.

## Other open items
- ROUTER/AM/MESSAGE: `am` segfaults at start intermittently (15 times since 27 Nov per `dmesg`); retries sometimes work.
- BD/ECM/SANC/CRR zips: read the real `PatchConfig.xml` and `params.conf` on 214 before running them.
- commons-logging "only 1.3.1 present" case: undecided.
- Nothing from this work is committed or pushed yet. Deploy to 1.250 follows "commit and push before updating the server".

## Log
- 24 Dec: network back; 214 found down (no OFSAA_MS1, no FICServer) after run 3. Started services + OFSAA_MS1 with the earlier start script (result below once done).
- 24 Dec: application back up on 214: `http://192.168.3.214:7001/FICHOME/` answers 200, 1 OFSAA_MS1, 1 FICServer, ROUTER/AM/MESSAGE all running (first agent check missed MESSAGE; one restart fixed it). Applied patches unchanged (last: 37529337). The paramiko timeout printed at the end of the start script is the known read timeout after the background launch of OFSAA_MS1, not a failure.
- 24 Dec: Java override code written and tested (see section above); not yet run on 214. Next: restart backend, hard-refresh the page, free ~2 GB on /u01 or untick app backup, start AAI 38681161.
- 24 Dec 12:53: **AAI 38681161 applied** (task 9ecd57be, backup off). params.conf step, Java override step and the installer all worked (`INSTALLER_EXIT_CODE=0`, recorded in `.ofsaa_applied_patches`). EAR rebuilt (9 min).
- 24 Dec 13:00: run marked failed at "Starting OFSAA services": FICServer and ICC would not start. Cause (read from `ficapp/icc/bin/nohup.out` and `ficapp/common/FICServer/bin/nohup.out`): `UnsupportedClassVersionError ... class file version 61.0, this version only recognizes up to 55.0`. The AAI patch put Java 17 classes into FICServer and ICC, but `/home/oracle/.profile` still starts them with Java 11. So after AAI the OFSAA services need Java 17 for good, not just the installer. State then: OFSAA_MS1 stopped (page down), FICServer and ICC down, ROUTER and AM running, MESSAGE not. Decision pending: switch the profile to Java 17 (JAVA_HOME, JAVA_BIN and the two LD_LIBRARY_PATH lines that mention jdk-11.0.16).
- 24 Dec 13:00-14:30: **restored 214/215 to the state before AAI** (after 37529337) on request. Used the pair from the first AAI run: app tar `OFSAA_BKP_UPGRADE_38681161_20261223_130419.tar.gz` (copied 215 -> 214, sha256 matched, 155 s) and DB dump `ofs_UPGRADE_bkp_20261223_132248` + `restore_metadata_UPGRADE_20261223_132248.sql` (on 215). No manifest exists for UPGRADE backups, so the app's `restore_application` and `restore_db_schemas` were called directly (script `restore_pre_aai.py` in the scratchpad). Steps: app files, EAR re-explode, DB import (10 min), then removed the `38681161` line from `/home/oracle/.ofsaa_applied_patches` (backup copy kept as `.bak_before_pre_aai_restore`).
- DB result: 4,793 tables (4,023 + 770), 12 invalid objects, 25 impdp errors/warnings; same as the earlier restore. The app reported "table count mismatch" (the known partition-line false alarm).
- Then started services and OFSAA_MS1 (profile still Java 11): page answers 200, one OFSAA_MS1, one FICServer, one ICC, ROUTER/AM/MESSAGE up (one agent restart needed). Applied: 38708811, 37515870, 37529329, 37529337.
- `/u01` on 214: 17 GB free (84%). My copy of the 10.7 GB tar is still on 214 in `/u01`; the original is on 215. To delete after confirming.
- **Open gap found:** the AAI step records the patch as applied BEFORE the services start. If the services then fail and the run restores a backup, the record is not removed (a restore only brings back /u01/OFSAA and the DB; the record lives in /home/oracle). Fix later: remove the record on restore, or record after the services are up.
- **Open decision before rerunning AAI:** the patch installed Java 17 classes (class file 61) when run under Java 17, and FICServer/ICC then fail on the Java 11 profile. Either move the oracle profile to Java 17 for good, or test whether the installer installs Java 11-compatible classes when it sees Java 11 (only valid if WebLogic is 14.1.1). Not decided.
- 28 Dec: decided to go to 8.1.2.12, which needs the oracle profile on Java 17. Root login for 214 had stopped working (password changed); user updated `.env`.
- 28 Dec: step 1 done: deleted my 10.7 GB tar copy on 214 (original stays on 215); `/u01` 27 GB free.
- 28 Dec: found that the AAI installer (24 Dec 12:16) had edited `/home/oracle/.profile` JVM args (removed `-XX:MaxPermSize`, `UseAdaptiveSizePolicy`, `UseParallelOldGC`; added `--add-opens=java.base/sun.net=ALL-UNNAMED`). A restore of /u01/OFSAA does NOT undo this, because the profile is outside /u01/OFSAA. Profile backups on 214: `.profile.bak_before_java_override_20261224_121522` (original, before AAI), `.profile.bak_before_java17_20261228_110417` (Java 11, AAI-edited), `.profile.bak_before_java17b_20261228_111220` (Java 11, AAI-edited, after my first botched attempt).
- 28 Dec: my first attempt at step 3 was wrong: the stop scripts ran without the profile loaded, so FICServer and ICC did not stop, three ICC processes ran at once, and my script rolled back on its own check. Fixed: stop with the profile sourced, kill leftovers by exact class-name pattern, start once, no auto rollback (`step3b.py` in the scratchpad).
- 28 Dec 11:15: **oracle profile now on Java 17** (`JAVA_HOME`/`JAVA_BIN` -> `/u01/oracle/Middleware/jdk-17.0.17`; the `jre/lib/amd64/server` LD_LIBRARY_PATH line removed because Java 17 has no `jre`). FICServer and ICC run on jdk-17.0.17, ROUTER/AM/MESSAGE up (one agent restart), page answers 200. Applied patches still end at 37529337; AAI not applied.
- Rollback to Java 11 (needed for 8.1.2.9 after a pre-AAI restore): stop services, copy `.profile.bak_before_java17b_20261228_111220` over `.profile`, start services.
- Next: user runs AAI 38681161 from the UI. Plan before that: fix the table-count check and the record-before-services gap, because both bite if AAI fails with the backup on.
