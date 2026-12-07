# Agent README

## Purpose

This document is the detailed operating guide for agents and maintainers working in this repository. It expands the high-level project notes from `AGENTS.md` into a step-by-step explanation of how installation, backup, restore, deployment, and step tracking behave.

Use this file when you need to understand:

- what each installation step actually does
- when backup is reused versus created fresh
- how restore targets are selected
- how the step tracker should look for each scenario
- what changes are safe versus risky in BD, ECM, SANC, backup, restore, and deployment flows

---

## System Overview

The application automates OFSAA installation on remote Linux servers through SSH.

The runtime flow is:

1. Frontend sends a request to a backend API.
2. Backend creates a `task_id` and starts async execution.
3. Frontend opens a WebSocket using that `task_id`.
4. Backend streams logs, step changes, status updates, and prompts.
5. Frontend renders the current module and the active step tracker.
6. On failure, backend may trigger backup validation, restore, cleanup, or checkpoint logic depending on the module and installation mode.

---

## Main Modules

The installation and deployment system has these major execution modules:

1. `BD_PACK`
2. `ECM_PACK`
3. `SANC_PACK`
4. `BACKUP`
5. `RESTORE`
6. `EAR_CREATION`
7. `DATASOURCE_CREATION`

Only one module should be active in the tracker at a time.

---

## Installation Modes

### Fresh

Fresh mode is the standard installation path.

- BD can run.
- ECM can run after BD.
- SANC can run after BD or after ECM depending on the request and available restore state.
- Backup validation occurs before ECM and before SANC.

### Addon

Addon mode is for adding ECM and/or SANC to an already prepared base environment.

- BD must not run.
- ECM and/or SANC can run.
- Backup validation still occurs before the selected addon module.
- Restore should roll back to the previously valid state, usually BD or ECM.

### Force Reinstall

Force reinstall mode is for rebuilding BD from scratch.

- BD must run.
- explicit confirmation is required
- stale ECM and SANC manifests are purged after BD completes
- any later SANC restore should use the current valid chain, not stale addon manifests

---

## Request Lifecycle

### Step 1: Frontend Submission

The frontend builds one combined installation payload from:

- common connection fields
- BD fields
- ECM fields if enabled
- SANC fields if enabled
- backup and restore configuration

The request is sent to `POST /api/installation/start`.

### Step 2: Backend Task Registration

The backend registers a new task in the task manager with:

- `task_id`
- current status
- current step
- current module
- progress
- log buffer
- task context

### Step 3: WebSocket Streaming

The log page opens `/ws/{task_id}` and receives:

- output lines
- step changes
- module changes
- prompt frames
- completion or failure state

### Step 4: Module Execution

The installation router runs modules in this order when enabled:

1. BD
2. backup after BD success
3. ECM
4. backup after ECM success
5. SANC
6. backup after SANC success

### Step 5: Failure Recovery

If ECM fails, restore targets BD.

If SANC fails, restore targets ECM first, then BD if ECM is unavailable.

---

## BD Pack Detailed Step Guide

BD is the baseline module. Treat BD logic as the most sensitive path.

### BD Step 1: Creating oracle user and oinstall group

Purpose:

- ensure the target server has the required OS user and group for OFSAA and Oracle-owned operations

What happens:

- checks for `oracle`
- checks for `oinstall`
- creates missing user/group
- aligns ownership assumptions used later by installer scripts

Why it matters:

- later scripts expect Oracle-owned files and profiles

### BD Step 2: Creating mount point `/u01`

Purpose:

- guarantee the standard OFSAA base path exists

What happens:

- creates `/u01`
- adjusts permissions and ownership if needed

Why it matters:

- kits, Java, Oracle paths, and FICHOME conventions depend on this mount point

### BD Step 3: Installing KSH and git

Purpose:

- install shell and version control dependencies required by installer scripts and repo preparation

What happens:

- installs `ksh`
- installs `git`
- verifies command availability

Why it matters:

- OFSAA scripts rely on Korn shell
- config flows pull content from Git-managed templates

### BD Step 4: Creating `.profile` file

Purpose:

- create or normalize `/home/oracle/.profile`

What happens:

- prepares base shell environment
- makes it safe to source Oracle runtime variables later

Why it matters:

- later interactive scripts source this profile before running

### BD Step 5: Installing Java and updating profile

Purpose:

- install the Java runtime required by OFSAA installer binaries and helper tools

What happens:

- downloads or resolves the repo-provided Java package
- installs Java under `/u01`
- updates profile with `JAVA_HOME`

Why it matters:

- `osc.sh`, setup scripts, and Java-based installers fail without this

### BD Step 6: Creating OFSAA directory structure

Purpose:

- build the expected application directory tree

What happens:

- prepares FICHOME and supporting directories
- applies permissions required for later deployment and runtime use

Why it matters:

- later script outputs and archive operations assume these paths exist

### BD Step 7: Checking Oracle client and updating profile

Purpose:

- detect Oracle client availability and update environment variables

What happens:

- checks client installation
- updates Oracle-related profile variables
- ensures database tools like `sqlplus`, `expdp`, and `impdp` can run

Why it matters:

- backup, restore, cleanup, and installer DB checks depend on the client environment

### BD Step 8: Setting up OFSAA installer and running environment check

Purpose:

- prepare installer kit and validate target environment before applying schema and pack content

What happens:

- downloads and extracts BD installer kit from repo material
- applies permissions
- runs environment check interactively
- answers prompts using callback logic when required

Why it matters:

- prevents moving into schema creation if the environment is not ready

### BD Step 9: Applying config XMLs/properties and running `osc.sh`

Purpose:

- patch installer config files with UI values and create database schemas

What happens:

- patches `OFS_BD_SCHEMA_IN.xml`
- patches `OFS_BD_PACK.xml`
- patches `default.properties`
- patches `OFSAAI_InstallConfig.xml`
- copies patched config into installer kit
- runs `osc.sh`

Why it matters:

- this is where schema structure and core installer metadata are materialized

Failure behavior:

- if `osc.sh` fails, cleanup logic kills Java, drops partially created schemas and tablespaces, and validates cleanup before failure is finalized

### BD Step 10: Installing BD PACK with `setup.sh SILENT`

Purpose:

- run the silent application install after schema creation succeeds

What happens:

- sources Oracle profile
- runs `setup.sh SILENT`
- streams live output and prompts if any

Why it matters:

- this completes the BD baseline application installation

After success:

- BD checkpoint is saved
- BD backup is taken
- in force reinstall mode stale ECM and SANC manifests are purged

---

## ECM Pack Detailed Step Guide

ECM is an addon module that depends on a valid BD baseline.

### ECM Precondition

Before ECM begins, backup governor validates that a usable BD backup exists.

If none exists:

- application tar backup is taken for `BD`
- DB schema backup is taken for `BD`
- a manifest is written

### ECM Step 1: Downloading and extracting ECM installer kit

Purpose:

- prepare the ECM installer material under `/u01/Installation_Kit/ECM_PACK_INSTALLATION_KIT`

### ECM Step 2: Setting ECM kit permissions

Purpose:

- ensure Oracle-owned execution and write access inside the extracted kit

### ECM Step 3: Applying ECM configuration files

Purpose:

- patch ECM-specific schema, properties, and OFSAAI config files from Git-managed templates

Files involved:

- `OFS_ECM_SCHEMA_IN.xml`
- `default.properties`
- `OFSAAI_InstallConfig.xml`

### ECM Step 4: Running ECM schema creator `osc.sh`

Purpose:

- create ECM schemas and database-side assets

Failure behavior:

- restore to BD state

### ECM Step 5: Running ECM `setup.sh SILENT`

Purpose:

- install ECM application layer after schema creation succeeds

Failure behavior:

- restore to BD state

After success:

- ECM backup is taken with tag `ECM`
- BD checkpoint is cleared

---

## SANC Pack Detailed Step Guide

SANC depends on the latest valid previous state.

That state is:

- `ECM` if ECM is part of the current or prior valid server state
- otherwise `BD`

### SANC Precondition

Before SANC begins, backup governor validates the previous state.

Possible backup targets before SANC:

- `ECM`
- `BD`

### SANC Step 1: Downloading and extracting SANC installer kit

Purpose:

- prepare the SANC installer material under `/u01/Installation_Kit/SANC_PACK_INSTALLATION_KIT`

### SANC Step 2: Setting SANC kit permissions

Purpose:

- align ownership and execution permissions for Oracle user operations

### SANC Step 3: Applying SANC configuration files

Purpose:

- patch SANC schema and properties from Git-managed templates

Files involved:

- `OFS_SANC_SCHEMA_IN.xml`
- `default.properties_CS`
- `default.properties_TFLT`
- `OFSAAI_InstallConfig.xml`

### SANC Step 4: Running SANC schema creator `osc.sh`

Purpose:

- create SANC-related schemas and DB-side assets

Failure behavior:

- restore to previous valid state, preferring ECM then BD

### SANC Step 5: Running SANC `setup.sh SILENT`

Purpose:

- install SANC application layer after schema creation succeeds

Failure behavior:

- restore to previous valid state, preferring ECM then BD

After success:

- SANC backup is taken with tag `SANC`

---

## Backup Detailed Step Guide

Backup is a separate module in the tracker and may run:

- before ECM
- before SANC
- after BD success
- after ECM success
- after SANC success

### Backup Decision Step: Validate or Create

Purpose:

- decide whether an existing valid backup can be reused or a fresh backup must be created

What happens:

- backup governor selects tag based on module and install mode
- manifest is loaded and validated if present
- if valid, backup is reused
- if missing or invalid, fresh backup is created

### Backup Tag Rules

For ECM gate:

- tag is `BD`

For SANC gate:

- tag is `ECM` if ECM manifest exists or ECM is part of the current valid state
- otherwise `BD`

After module success:

- BD success writes `BD`
- ECM success writes `ECM`
- SANC success writes `SANC`

### Backup Step: Taking application backup (tar)

Purpose:

- archive the OFSAA application state

What happens:

- creates `OFSAA_BKP_<TAG>_<timestamp>.tar.gz`

### Backup Step: Taking DB schema backup

Purpose:

- export relevant schemas using Data Pump

What happens:

- creates dump files like `ofs_<TAG>_bkp_<timestamp>_%U.dmp`
- writes log file `ofs_<TAG>_bkp_<timestamp>.log`
- writes metadata file `restore_metadata_<TAG>_<timestamp>.sql`

### Backup Manifest Write

Purpose:

- persist the relationship between application tar, DB dump, DB service, schemas, and tag

Why it matters:

- restore relies on this manifest rather than guessing files blindly

---

## Restore Detailed Step Guide

Restore runs when ECM or SANC fails and rollback is possible.

### ECM Failure Restore

Target:

- always `BD`

High-level steps:

1. select latest valid `BD` manifest
2. restore application tar
3. restore DB schemas from `BD` dump files
4. unlock or recover schemas as needed

### SANC Failure Restore

Target preference:

1. `ECM`
2. `BD`

High-level steps:

1. select latest valid manifest in priority order
2. update tracker to show actual restore target
3. restore application tar
4. restore DB schemas from target-tag dump files
5. complete rollback context logging

### Restore Phases

The restore tracker should show:

1. restoring to the selected state
2. restoring application
3. restoring DB schemas

---

## Deployment Detailed Step Guide

Deployment uses `EAR_CREATION` and optionally datasource creation logic.

### Deployment Step 1: Initializing EAR creation & exploding

Purpose:

- prepare EAR generation workflow and runtime directories

### Deployment Step 2: Granting database privileges

Purpose:

- grant required privileges to ATOMIC and CONFIG users

### Deployment Step 3: Running EAR creation & exploding script

Purpose:

- build and explode FICHOME artifacts

### Deployment Step 4: Running `startofsaa.sh`

Purpose:

- bring services up in the expected deployment order

### Deployment Step 5: Running `checkofsaa.sh`

Purpose:

- verify service status before WebLogic deployment

### Deployment Step 6: Datasources + App Deployment

Purpose:

- create or replace WebLogic datasources
- undeploy and redeploy FICHOME application

---

## Step Tracker Behavior

The left-side tracker is module-based.

Rules:

1. only one module should own the tracker at a time
2. `BACKUP` should show only the current backup scenario, not all generic backup possibilities
3. `RESTORE` should show the actual restore target selected for the running scenario
4. after backup validation completes, the tracker must return to the owning module before module steps continue
5. final completion should use the actual last active module, not always BD

### Tracker Dot Meaning

- white: active step
- green: completed step in the current module
- gray: not reached yet

### Backup Tracker Expected Patterns

If reusing a backup:

- only validation step is shown

If creating a fresh backup:

- validation step
- tagged application backup step
- tagged DB backup step

Examples:

- `Validating backup before ECM`
- `Taking application backup (tar) [BD]`
- `Taking DB schema backup [BD]`

### Restore Tracker Expected Patterns

Examples:

- `Restoring to BD state after ECM failure`
- `Restoring to ECM state after SANC failure`
- `Restoring to BD state after SANC failure`
- `Restoring application`
- `Restoring DB schemas`

---

## Scenario Matrix

### BD Only

Execution order:

1. BD steps 1-10
2. BD backup
3. complete

Tracker sequence:

- `BD Pack`
- `Backup`

### BD + ECM

Execution order:

1. BD steps
2. BD backup
3. validate backup before ECM
4. ECM steps
5. ECM backup

Tracker sequence:

- `BD Pack`
- `Backup`
- `ECM Pack`
- `Backup`

### BD + SANC

Execution order:

1. BD steps
2. BD backup
3. validate backup before SANC
4. SANC steps
5. SANC backup

Tracker sequence:

- `BD Pack`
- `Backup`
- `SANC Pack`
- `Backup`

### BD + ECM + SANC

Execution order:

1. BD steps
2. BD backup
3. validate before ECM
4. ECM steps
5. ECM backup
6. validate before SANC
7. SANC steps
8. SANC backup

Tracker sequence:

- `BD Pack`
- `Backup`
- `ECM Pack`
- `Backup`
- `SANC Pack`
- `Backup`

### Addon ECM

Execution order:

1. validate existing BD backup
2. ECM steps
3. ECM backup

Tracker sequence:

- `Backup`
- `ECM Pack`
- `Backup`

### Addon SANC

Execution order:

1. validate previous state, preferring ECM then BD
2. SANC steps
3. SANC backup

Tracker sequence:

- `Backup`
- `SANC Pack`
- `Backup`

### Force Reinstall BD

Execution order:

1. rebuild BD from scratch
2. BD backup
3. purge stale ECM and SANC manifests

Tracker sequence:

- `BD Pack`
- `Backup`

### Force Reinstall BD + ECM

Execution order:

1. BD rebuild
2. BD backup
3. ECM steps
4. ECM backup

Tracker sequence:

- `BD Pack`
- `Backup`
- `ECM Pack`
- `Backup`

### Force Reinstall BD + SANC

Execution order:

1. BD rebuild
2. BD backup
3. validate previous state for SANC, which will now be BD
4. SANC steps
5. SANC backup

Tracker sequence:

- `BD Pack`
- `Backup`
- `SANC Pack`
- `Backup`

### Force Reinstall BD + ECM + SANC

Execution order:

1. BD rebuild
2. BD backup
3. ECM steps
4. ECM backup
5. SANC steps
6. SANC backup

Tracker sequence:

- `BD Pack`
- `Backup`
- `ECM Pack`
- `Backup`
- `SANC Pack`
- `Backup`

---

## Git-Managed Config Rules

Config templates are patched in the repo clone on the remote host first, then copied into installer kit locations, then committed and pushed if changed.

This applies to:

- BD config files
- ECM config files
- SANC config files

Implication:

- a step may update Git-managed content and the installer kit in the same flow

---

## Important Safety Rules

1. BD path behavior must remain backward compatible.
2. New ECM and SANC fields must be additive and optional.
3. ECM and SANC failures must not corrupt the previous valid state.
4. Backup tags must match the actual module state being created or restored.
5. Tracker module and tracker steps must describe the real running scenario, not a generic superset.
6. SANC restore must show the selected restore target, not only a generic previous-state label.
7. Final completed step must correspond to the actual last executed module.

---

## Recommended Reading Order For Agents

When modifying behavior in this repo, read in this order:

1. `AGENTS.md`
2. `AGENT_README.md`
3. `backend/routers/installation.py`
4. `backend/services/installation_service.py`
5. `backend/services/installer.py`
6. `backend/services/backup_restore_governor.py`
7. `backend/services/recovery_service.py`
8. `frontend/src/app/logs/[taskId]/page.tsx`

This order helps you understand orchestration first, service delegation second, implementation details third, and tracker rendering last.