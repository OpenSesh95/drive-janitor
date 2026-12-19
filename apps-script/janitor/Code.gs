/*
 * Drive Janitor (bounded writes) — Apps Script original.
 * Auto-moves only the obvious; everything else is a proposal.
 * DRY_RUN ships true; no destructive call exists in this file.
 * Configure PROTECTED_FOLDER_NAMES for your Drive before use.
 * The Python port lives in ../../src/drive_janitor.py.
 */

var MAX_AUTO_MOVES_PER_RUN = 50; // blast-radius cap; excess degrades to proposals
var BATCH_SIZE = 100;            // candidates per log-flush batch
var BATCH_SOFT_MS = 270000;      // ~4.5 min soft cap per run; the rest resumes next cycle
var CHECKPOINT_ID_CAP = 250;     // pending IDs stored for resume (the unstamped watermark re-finds the rest)
var ENUM_CANDIDATE_CAP = 500;    // Delta E: candidates collected per run, bounded (was unbounded —
                                 // a stale watermark could hand the run the whole Drive as File objects)
var ENUM_SOURCE_CAP = 200;       // Delta E cure (MITYA F1): per-source share of the cap. Root-first
                                 // order starved delta/staging indefinitely (root never drains in
                                 // DRY mode, so the same first 500 root files re-filled every run
                                 // and the watermark never advanced). Sources now run delta ->
                                 // staging -> root, each capped at 200, total capped at 500, so
                                 // every source is reached every run; a source over its share
                                 // leaves the rest in the window (PARTIAL, watermark holds) —
                                 // in DRY mode the head never drains, so the tail waits for a
                                 // cycle whose watermark advances (see R1 in the DELTA-E record).
var ANCESTOR_CACHE_ = {};        // Delta E: per-run memo of ancestor sets (reset at every run start)
var FURNITURE_FOLDER_NAME = 'Drive Janitor';
var CONVENTION_PATTERNS = ['organization_log', 'organization log', 'org_log', 'org-log'];
var PROP_KEYS = {
  PROTECTED_IDS: 'PROTECTED_IDS', LOG_FOLDER_ID: 'LOG_FOLDER_ID',
  LOG_FILE_ID: 'LOG_FILE_ID', PROPOSALS_FILE_ID: 'PROPOSALS_FILE_ID',
  TAXONOMY_FILE_ID: 'TAXONOMY_FILE_ID', STATE_FILE_ID: 'STATE_FILE_ID',
  SEATS_FILE_ID: 'SEATS_FILE_ID', MAP_FILE_ID: 'MAP_FILE_ID',
  PROPOSALS_DIR_ID: 'PROPOSALS_DIR_ID',
  DRY_RUN: 'DRY_RUN', WATERMARK: 'WATERMARK', CHECKPOINT: 'CHECKPOINT'
};

// ---------------------------------------------------------------- setup

/**
 * One-time setup, run in the owner's staging session (his consent click
 * precedes it). Pins protected IDs, creates the furniture files, sets
 * DRY_RUN = true, installs the weekly trigger.
 */
function setupJanitor() {
  var props = PropertiesService.getScriptProperties();
  var root = DriveApp.getRootFolder();

  // Pin protected trees by ID: EVERY folder carrying a protected name,
  // wherever it sits. The Dec 4 census shows two distinct folders named
  // the same protected name under different parents, so a
  // root-level-only pin would miss real trees. Over-pinning a same-named
  // folder is the fail-safe direction; the pinned set prints in the
  // setup log line for the owner's eye.
  var protectedIds = [], seenPin = {};
  PROTECTED_FOLDER_NAMES.forEach(function (name) {
    var it = DriveApp.getFoldersByName(name);
    while (it.hasNext()) {
      var f = it.next();
      if (!seenPin[f.getId()]) { seenPin[f.getId()] = true; protectedIds.push(f.getId()); }
    }
  });
  props.setProperty(PROP_KEYS.PROTECTED_IDS, JSON.stringify(protectedIds));

  // Furniture folder + files (the script's own; see header note).
  var folder = findOrCreateFolder_(root, FURNITURE_FOLDER_NAME);
  props.setProperty(PROP_KEYS.LOG_FOLDER_ID, folder.getId());
  var logFile = findOrCreateFile_(folder, 'execution-log.jsonl', '');
  var propFile = findOrCreateFile_(folder, 'proposals.md',
    '# Drive Janitor — Proposals (numbered; PENDING until the owner taps)\n');
  var taxFile = findOrCreateFile_(folder, 'taxonomy.json', JSON.stringify({
    _note: 'Destination rules. match: {nameContains:[..], nameRegex:"..", mimeTypes:[..]}; ' +
      'destinationFolderId + destinationLabel; staging:true marks a holding-pen folder.',
    rules: []
  }, null, 2));
  var stateFile = findOrCreateFile_(folder, 'state.json', '{}');
  // Amendment 1: the seats manifest (starter shape; the desk replaces
  // its content at staging with the package seats-manifest.json — the
  // script reads it, never writes it).
  var seatsFile = findOrCreateFile_(folder, 'seats-manifest.json', JSON.stringify({
    _note: 'Seats of record for front-door upkeep (Amendment 1). Replaced at ' +
      'staging with the package seats-manifest.json; changes only by a ruling ' +
      'act outside this script.',
    version: 1, seats: [], card: null
  }, null, 2));
  // Amendment 2: the target-map input. MAP_APPROVED ships FALSE — while
  // false, every routing candidate is a proposal.
  var mapFile = findOrCreateFile_(folder, 'target-map.json', JSON.stringify({
    _note: 'Machine-readable target map (Amendment 2). approved ships false; ' +
      'the flag flips only when the map of record carries the owner\'s markup, ' +
      'landed here by a desk act.',
    state: 'DRAFT', approved: false, homes: [], protectedZoneIds: []
  }, null, 2));
  // Proposal markers live here, one small file per proposal, titled
  // 'P-<n> · <class> · <file name>' so the weekly digest can enumerate
  // them as metadata.
  var propDir = findOrCreateFolder_(folder, 'proposals');
  props.setProperty(PROP_KEYS.LOG_FILE_ID, logFile.getId());
  props.setProperty(PROP_KEYS.PROPOSALS_FILE_ID, propFile.getId());
  props.setProperty(PROP_KEYS.TAXONOMY_FILE_ID, taxFile.getId());
  props.setProperty(PROP_KEYS.STATE_FILE_ID, stateFile.getId());
  props.setProperty(PROP_KEYS.SEATS_FILE_ID, seatsFile.getId());
  props.setProperty(PROP_KEYS.MAP_FILE_ID, mapFile.getId());
  props.setProperty(PROP_KEYS.PROPOSALS_DIR_ID, propDir.getId());
  if (props.getProperty(PROP_KEYS.DRY_RUN) === null) {
    props.setProperty(PROP_KEYS.DRY_RUN, 'true'); // ships in dry-run
  }
  if (!props.getProperty(PROP_KEYS.WATERMARK)) {
    props.setProperty(PROP_KEYS.WATERMARK, new Date().toISOString());
  }
  // Idempotent trigger install: create only if no runJanitor trigger
  // exists, so a re-run of setup can never stack a duplicate. (The
  // skip-if-exists shape is deliberate — it keeps this file free of any
  // destroy-class call token, so the greppable-absence proof stays clean.)
  var haveTrigger = ScriptApp.getProjectTriggers().some(function (t) {
    return t.getHandlerFunction() === 'runJanitor';
  });
  if (!haveTrigger) {
    ScriptApp.newTrigger('runJanitor').timeBased()
      .onWeekDay(ScriptApp.WeekDay.SUNDAY).atHour(16).nearMinute(30).create();
  }
  appendLog_([logLine_('SETUP', null, 'protectedIds=' + protectedIds.join(',') +
    ' dryRun=' + props.getProperty(PROP_KEYS.DRY_RUN) + ' mapApproved=false (ships false)')]);
}

/**
 * Promotion to live mode. Named later act: run ONLY after the census
 * test gate has passed AND the dry-run output has been read (both).
 */
function setupPromoteToLive() {
  PropertiesService.getScriptProperties().setProperty(PROP_KEYS.DRY_RUN, 'false');
  appendLog_([logLine_('PROMOTE', null, 'DRY_RUN set false by setup act')]);
}

// ---------------------------------------------------------------- main run

/** Trigger target. A hard failure lands in the log + a FAILED run
 *  marker and stops — no retry loop, no direct reach for the owner;
 *  the weekly digest prints it. */
function runJanitor() {
  try {
    runJanitorMain_();
  } catch (e) {
    recordRunFailure_(e);
  }
}

function runJanitorMain_() {
  var props = PropertiesService.getScriptProperties();
  var cfg = loadConfig_(props);
  var startMs = Date.now();
  ANCESTOR_CACHE_ = {}; // Delta E: ancestry memo is per-run only — Drive changes between runs
  var checkpoint = loadCheckpoint_(props);
  // F2 across a resumed chain: the watermark stamps the START of the
  // run that began the chain, so nothing that changed mid-chain falls
  // out of the delta window.
  var batchStartIso = checkpoint ? checkpoint.batchStartIso : new Date().toISOString();
  var runId = Utilities.formatDate(new Date(), 'UTC' /* set your timezone */, "yyyy-MM-dd'T'HH:mm") +
    '-' + Math.floor(Math.random() * 1e6);
  var dry = cfg.dryRun;
  var lines = [], proposals = [], moves = 0, furnitureSkips = 0;
  lines.push(logLine_('RUN-START', null, 'mode=' + (dry ? 'DRY' : 'LIVE') +
    ' mapApproved=' + cfg.mapApproved + ' mapState=' + cfg.mapState +
    ' resumed=' + (checkpoint ? 'yes' : 'no') + ' runId=' + runId));

  // Folder upkeep first (Amendment 1), so the structure stands before
  // candidates classify against it.
  upkeepFrontDoor_(cfg, dry, lines, proposals);
  flush_(lines, proposals, cfg);
  lines = []; proposals = [];

  // Work list: checkpoint-pending files first (the staged batch
  // resumes), then this cycle's fresh enumeration.
  var work = [], inWork = {};
  if (checkpoint) {
    checkpoint.pendingIds.forEach(function (id) {
      try {
        var f = DriveApp.getFileById(id);
        work.push(f); inWork[id] = true;
      } catch (e) {
        lines.push(logLine_('RESUME-GONE', null, 'checkpoint id no longer resolves: ' + id));
      }
    });
  }
  var candidates = enumerateCandidates_(cfg, startMs);
  var enumCapped = candidates.capped || candidates.sourceCapped;
  if (candidates.capped || candidates.sourceCapped) {
    lines.push(logLine_('ENUM-CAP', null, 'candidate enumeration ' +
      (candidates.capped ? 'stopped at ' + ENUM_CANDIDATE_CAP + ' files (' + candidates.reason + ')' :
        'hit a per-source share cap') + '; per-source ' +
      'delta/staging/root = ' + candidates.perSource.delta + '/' +
      candidates.perSource.staging + '/' + candidates.perSource.root +
      ' (each capped at ' + ENUM_SOURCE_CAP + '); the rest stays ' +
      'in the delta window for the next cycle — a capped run holds ' +
      'the watermark, so nothing falls out of the delta window'));
  }
  candidates.files.forEach(function (f) {
    if (!inWork[f.getId()]) { work.push(f); inWork[f.getId()] = true; }
  });
  var dupKeys = duplicateKeys_(work);

  var idx = 0, partial = false;
  while (idx < work.length) {
    var batchLines = [], batchProposals = [], batchCount = 0;
    while (idx < work.length && batchCount < BATCH_SIZE) {
      var file = work[idx++]; batchCount++;
      if (isFurniture_(file, cfg)) { furnitureSkips++; continue; }
      var verdict = classify_(file, cfg, dupKeys);
      if (verdict.action === 'AUTO_MOVE') {
        if (moves >= MAX_AUTO_MOVES_PER_RUN) {
          batchProposals.push(proposal_(file, 'CAP', 'auto-move cap (' + MAX_AUTO_MOVES_PER_RUN + ') reached this run'));
          batchLines.push(logLine_('CAP-DEFER', file, verdict.reason));
          continue;
        }
        if (dry) {
          batchLines.push(logLine_('WOULD-MOVE', file, 'to ' + verdict.destLabel + ' — ' + verdict.reason));
          moves++; // would-moves count against the same cap, so the dry report shows cap behavior
        } else {
          var ok = doMove_(file, verdict.destFolder);
          batchLines.push(logLine_(ok ? 'MOVE' : 'MOVE-FAILED', file,
            'to ' + verdict.destLabel + ' — ' + verdict.reason));
          if (ok) moves++;
        }
      } else if (verdict.action === 'PROPOSE') {
        batchProposals.push(proposal_(file, verdict.class, verdict.reason));
        batchLines.push(logLine_('PROPOSE', file, verdict.class + ' — ' + verdict.reason));
      } else { // SKIP
        batchLines.push(logLine_(verdict.class, file, verdict.reason));
      }
      if (Date.now() - startMs > BATCH_SOFT_MS) break;
    }
    flush_(batchLines, batchProposals, cfg);
    proposals = proposals.concat(batchProposals);
    if (idx < work.length && Date.now() - startMs > BATCH_SOFT_MS) { partial = true; break; }
  }

  var status = (partial || enumCapped) ? 'PARTIAL' : 'OK';
  lines.push(logLine_('RUN-END', null, 'moves=' + moves + ' proposals=' + proposals.length +
    ' furnitureSkips=' + furnitureSkips + ' status=' + status + ' runId=' + runId));
  appendLog_(lines);
  if (partial || enumCapped) {
    var pending = work.slice(idx).map(function (f) { return f.getId(); });
    var stored = pending.slice(0, CHECKPOINT_ID_CAP);
    props.setProperty(PROP_KEYS.CHECKPOINT, JSON.stringify({
      pendingIds: stored, batchStartIso: batchStartIso
    }));
    if (pending.length > stored.length) {
      appendLog_([logLine_('CHECKPOINT', null, 'pending list capped at ' + CHECKPOINT_ID_CAP +
        ' ids; the unstamped watermark re-enumerates the rest next cycle')]);
    }
    // Watermark does NOT advance on a partial run.
  } else {
    props.setProperty(PROP_KEYS.CHECKPOINT, '');
    props.setProperty(PROP_KEYS.WATERMARK, batchStartIso);
  }
  createRunMarker_(cfg, dry, moves, proposals.length, status);
  writeState_(cfg, { lastRun: runId, mode: dry ? 'DRY' : 'LIVE', moves: moves,
    proposals: proposals.length, status: status });
}

/** The failure path: log it, mark it, stop. Best-effort throughout —
 *  a failure inside the failure path must not mask the original one. */
function recordRunFailure_(e) {
  var msg = String((e && e.message) || e).slice(0, 200);
  try {
    appendLog_([logLine_('RUN-FAILED', null, msg)]);
  } catch (e2) { /* the log write itself failed; the marker is the second print */ }
  try {
    var props = PropertiesService.getScriptProperties();
    var cfg = loadConfig_(props);
    var folder = DriveApp.getFolderById(cfg.logFolderId);
    var dateStr = Utilities.formatDate(new Date(), 'UTC' /* set your timezone */, 'yyyy-MM-dd');
    folder.createFile('run · ' + dateStr + ' · FAILED — ' + msg.slice(0, 80),
      JSON.stringify({ status: 'FAILED', error: msg }));
    writeState_(cfg, { lastRun: 'FAILED', error: msg });
  } catch (e3) { /* nothing further can print from inside this run */ }
}

function loadCheckpoint_(props) {
  try {
    var raw = props.getProperty(PROP_KEYS.CHECKPOINT);
    if (!raw) return null;
    var cp = JSON.parse(raw);
    if (!cp || !cp.pendingIds || !cp.pendingIds.length) return null;
    return cp;
  } catch (e) { return null; }
}

/** Flush one batch: log lines append, proposals append + their markers. */
function flush_(lines, proposals, cfg) {
  if (lines.length) appendLog_(lines);
  if (proposals.length) {
    var numbered = appendProposals_(proposals, cfg);
    createProposalMarkers_(numbered, cfg);
  }
}

// ------------------------------------------------------- folder upkeep (A1)

/**
 * Front-door upkeep (Amendment 1). Per manifest seat: a missing seat
 * folder is created at Drive root (auto act, logged) and its README
 * lands in the same act from the manifest's text of record — initial
 * creation rides the creation act. A README missing from a folder
 * this act did not just create, or any README / card content that
 * differs from the text of record, is a PROPOSAL — subsequent content
 * changes are propose-only, always. The shared card's initial
 * creation at root rides the same first act.
 */
function upkeepFrontDoor_(cfg, dry, lines, proposals) {
  var root = DriveApp.getRootFolder();
  cfg.seats.forEach(function (seat) {
    if (isProtectedName_(seat.folderName)) {
      lines.push(logLine_('UPKEEP-REFUSED', null, seat.folderName +
        ' — the manifest names a protected tree; refused, printed'));
      return;
    }
    var folder = rootChildFolder_(root, seat.folderName);
    if (!folder) {
      if (dry) {
        lines.push(logLine_('WOULD-CREATE-SEAT', null, seat.folderName +
          ' at Drive root — seat ruled in (seats manifest)'));
        lines.push(logLine_('WOULD-CREATE-README', null, seat.folderName + '/' + seat.readmeTitle +
          ' — initial README rides the seat-creation act'));
        return;
      }
      folder = root.createFolder(seat.folderName);
      lines.push(logLine_('CREATE-SEAT', folder,
        'seat ruled in (seats manifest); parent = Drive root'));
      var rf = folder.createFile(seat.readmeTitle, seat.readmeText);
      lines.push(logLine_('CREATE-README', rf,
        'initial README from the manifest text of record — rides the seat-creation act; md5 ' +
        md5Hex_(seat.readmeText)));
      return;
    }
    var readme = childFile_(folder, seat.readmeTitle);
    if (!readme) {
      proposals.push(proposal_(
        pseudoFile_(seat.folderName + '/' + seat.readmeTitle, folder.getId()),
        'README-MISSING',
        'seat folder exists without its README — create it from the manifest text of ' +
        'record (propose-only: this folder was not created by the creation act)'));
      lines.push(logLine_('PROPOSE', null, 'README-MISSING — ' + seat.folderName));
      return;
    }
    if (md5Hex_(readme.getBlob().getDataAsString()) !== seat.readmeMd5) {
      proposals.push(proposal_(readme, 'README-STALE',
        'README content differs from the manifest text of record — content changes are propose-only'));
      lines.push(logLine_('PROPOSE', readme, 'README-STALE — ' + seat.folderName));
    } else {
      lines.push(logLine_('UPKEEP-OK', readme, seat.folderName + ' — folder present, README current'));
    }
  });
  if (cfg.card) {
    var card = childFile_(root, cfg.card.title);
    if (!card) {
      if (dry) {
        lines.push(logLine_('WOULD-CREATE-CARD', null, cfg.card.title +
          ' at Drive root — initial creation rides the first upkeep act'));
      } else {
        card = root.createFile(cfg.card.title, cfg.card.text);
        lines.push(logLine_('CREATE-CARD', card,
          'shared card, initial creation from the manifest text of record; md5 ' +
          md5Hex_(cfg.card.text)));
      }
    } else if (md5Hex_(card.getBlob().getDataAsString()) !== cfg.card.md5) {
      proposals.push(proposal_(card, 'CARD-STALE',
        'shared card content differs from the manifest text of record — content changes are propose-only'));
      lines.push(logLine_('PROPOSE', card, 'CARD-STALE — ' + cfg.card.title));
    } else {
      lines.push(logLine_('UPKEEP-OK', card, cfg.card.title + ' — present, current'));
    }
  }
}

function isProtectedName_(name) {
  var t = String(name || '').toLowerCase();
  return PROTECTED_FOLDER_NAMES.indexOf(t) !== -1;
}

function rootChildFolder_(root, name) {
  var it = root.getFoldersByName(name);
  return it.hasNext() ? it.next() : null;
}

function childFile_(folder, name) {
  var it = folder.getFilesByName(name);
  return it.hasNext() ? it.next() : null;
}

/** A stand-in with the File surface the proposal writer uses. */
function pseudoFile_(name, id) {
  return {
    getName: function () { return name; },
    getId: function () { return id; }
  };
}

function md5Hex_(text) {
  var bytes = Utilities.computeDigest(Utilities.DigestAlgorithm.MD5,
    Utilities.newBlob(text).getBytes());
  return bytes.map(function (b) {
    var h = ((b + 256) % 256).toString(16);
    return h.length === 1 ? '0' + h : h;
  }).join('');
}

// ---------------------------------------------------------------- enumeration

/**
 * Candidate enumeration, Delta E shape: bounded, not whole-corpus.
 * Sources run delta-since-watermark first, then staging folders, then
 * loose-at-root — each with its own share of the cap (MITYA F1 cure:
 * root-first order starved delta/staging, because root files never
 * drain in DRY mode and the same first 500 re-filled every run).
 * The collection stops at ENUM_CANDIDATE_CAP files total or when the
 * run's soft time budget is spent — the remainder stays in the delta
 * window (the watermark does not advance on a capped run's behalf;
 * the run loop's partial handling covers it) instead of being held
 * in memory as File objects for a run that cannot reach them. */
function enumerateCandidates_(cfg, startMs) {
  var seen = {}, out = [], capped = false, reason = '';
  var perSource = { delta: 0, staging: 0, root: 0 };
  var sourceCapped = false; // a source hit its 200 share: unenumerated files of
  // that source must stay in the window (PARTIAL, watermark holds),
  // or they would fall out of the delta window when it advances.
  function add(file, source) {
    if (capped) return;
    if (perSource[source] >= ENUM_SOURCE_CAP) { sourceCapped = true; return; }
    if (!seen[file.getId()]) {
      seen[file.getId()] = true; out.push(file); perSource[source]++;
    }
    if (out.length >= ENUM_CANDIDATE_CAP) { capped = true; reason = 'cap ' + ENUM_CANDIDATE_CAP + ' reached'; }
    else if (startMs && (Date.now() - startMs > BATCH_SOFT_MS)) { capped = true; reason = 'soft time budget spent during enumeration'; }
  }
  // (b) delta since watermark — first, so the time-sensitive window is always reached
  var wm = cfg.watermark;
  if (wm && !capped) {
    var q = "modifiedDate > '" + Utilities.formatDate(new Date(wm), 'UTC', "yyyy-MM-dd'T'HH:mm:ss") + "'";
    var delta = DriveApp.searchFiles(q);
    while (delta.hasNext() && !capped && perSource.delta < ENUM_SOURCE_CAP) add(delta.next(), 'delta');
    if (!capped && perSource.delta >= ENUM_SOURCE_CAP && delta.hasNext()) sourceCapped = true;
  }
  // (c) staging (holding-pen) folders named by taxonomy rules
  cfg.taxonomy.forEach(function (rule) {
    if (capped) return;
    if (rule.staging && rule.sourceFolderId) {
      try {
        var sf = DriveApp.getFolderById(rule.sourceFolderId).getFiles();
        while (sf.hasNext() && !capped && perSource.staging < ENUM_SOURCE_CAP) add(sf.next(), 'staging');
        if (!capped && perSource.staging >= ENUM_SOURCE_CAP && sf.hasNext()) sourceCapped = true;
      } catch (e) { /* staging folder gone; taxonomy issue surfaces via proposals on other files */ }
    }
  });
  // (a) loose at root — last, so it can never crowd out delta/staging
  var rootFiles = DriveApp.getRootFolder().getFiles();
  while (rootFiles.hasNext() && !capped && perSource.root < ENUM_SOURCE_CAP) add(rootFiles.next(), 'root');
  if (!capped && perSource.root >= ENUM_SOURCE_CAP && rootFiles.hasNext()) sourceCapped = true;
  return { files: out, capped: capped, reason: reason,
    perSource: perSource, sourceCapped: sourceCapped };
}

function duplicateKeys_(files) {
  var map = {}, dups = {};
  files.forEach(function (f) {
    var k = f.getName() + '|' + f.getSize();
    if (map[k]) { dups[k] = true; dups[map[k]] = true; }
    map[k] = f.getId();
  });
  var out = {};
  files.forEach(function (f) { if (dups[f.getId()]) out[f.getId()] = true; });
  return out;
}

// ---------------------------------------------------------------- classification

/**
 * The Nov 6 predicate, as amended. Returns {action: AUTO_MOVE|PROPOSE|SKIP, ...}.
 * Order matters: protection first (pinned trees, then the map's
 * protected zones), furniture, the front-door structure, then the
 * propose-only classes, then the taxonomy match that alone can make a
 * move "obvious" — and even that verdict degrades to a proposal while
 * MAP_APPROVED is false (Amendment 2).
 */
function classify_(file, cfg, dupKeys) {
  var anc = ancestorIds_(file);
  if (anc === null) {
    return { action: 'PROPOSE', class: 'UNRESOLVED', reason: 'ancestry could not be resolved (fail-closed)' };
  }
  for (var i = 0; i < cfg.protectedIds.length; i++) {
    if (anc[cfg.protectedIds[i]]) {
      return { action: 'SKIP', class: 'SKIP-PROTECTED', reason: 'inside a protected tree' };
    }
  }
  for (var z = 0; z < cfg.mapProtectedIds.length; z++) {
    if (anc[cfg.mapProtectedIds[z]]) {
      return { action: 'SKIP', class: 'SKIP-PROTECTED', reason: 'inside a target-map protected zone' };
    }
  }
  if (file.getId() === cfg.logFolderId) {
    return { action: 'SKIP', class: 'SKIP-FURNITURE', reason: 'the script\'s own folder' };
  }
  if (file.getMimeType() === MimeType.FOLDER && cfg.seatFolderNames[file.getName()]) {
    var seatParent = firstParent_(file);
    if (seatParent && seatParent.getId() === DriveApp.getRootFolder().getId()) {
      return { action: 'SKIP', class: 'SKIP-FRONT-DOOR', reason: 'a front-door seat folder (Amendment 1 structure)' };
    }
  }
  // F2 cure (Gate finding on the amendment pass, 2026-12-05): the
  // front-door skip covers the whole Amendment 1 structure, not only
  // the seat folders themselves — the shared card (a file at root) and
  // the contents of a seat folder (the READMEs) are structure, never
  // move candidates, whatever the taxonomy says.
  var firstPar = firstParent_(file);
  if (file.getMimeType() !== MimeType.FOLDER && cfg.card && cfg.card.title &&
      file.getName() === cfg.card.title && firstPar &&
      firstPar.getId() === DriveApp.getRootFolder().getId()) {
    return { action: 'SKIP', class: 'SKIP-FRONT-DOOR', reason: 'the front-door shared card (Amendment 1 structure)' };
  }
  if (firstPar && cfg.seatFolderNames[firstPar.getName()]) {
    var grandPar = firstParent_(firstPar);
    if (grandPar && grandPar.getId() === DriveApp.getRootFolder().getId()) {
      return { action: 'SKIP', class: 'SKIP-FRONT-DOOR', reason: 'inside a front-door seat folder (Amendment 1 structure)' };
    }
  }
  if (file.getMimeType() === MimeType.FOLDER) {
    // F3 (desk decision, on the record): the delta search returns folders
    // too, and a name-only rule could otherwise match a whole tree.
    // Folders are propose-only, never auto-moved — moving a tree on a
    // name match is the opposite of "obvious". (The Nov 6 model speaks
    // to files and is silent on folder moves; this default stands until
    // the owner rules otherwise.)
    return { action: 'PROPOSE', class: 'FOLDER', reason: 'folder tree — propose-only (F3): a name match never auto-moves a tree' };
  }
  var me = Session.getEffectiveUser().getEmail();
  if (!file.getOwner() || file.getOwner().getEmail() !== me) {
    return { action: 'PROPOSE', class: 'NOT-OWNED', reason: 'owned by someone else' };
  }
  if (file.getSharingAccess() !== DriveApp.Access.PRIVATE ||
      file.getViewers().length > 0 || file.getEditors().length > 0) {
    return { action: 'PROPOSE', class: 'SHARED', reason: 'shared file (propose-only class)' };
  }
  if (dupKeys[file.getId()]) {
    return { action: 'PROPOSE', class: 'DUPLICATE', reason: 'same name+size as another candidate (propose which copy survives)' };
  }
  var parent = firstParent_(file);
  var atRoot = parent && parent.getId() === DriveApp.getRootFolder().getId();
  if (parent && !atRoot && folderHasConventionLog_(parent)) {
    return { action: 'PROPOSE', class: 'CONVENTION', reason: 'current folder carries its own organization log' };
  }
  // Taxonomy: exactly one matching rule with a live, unprotected destination.
  var matches = [];
  cfg.taxonomy.forEach(function (rule) {
    if (ruleMatches_(rule, file)) matches.push(rule);
  });
  var liveMatches = [];
  matches.forEach(function (rule) {
    var dest = null;
    try { dest = DriveApp.getFolderById(rule.destinationFolderId); } catch (e) { dest = null; }
    if (!dest) return;
    var dAnc = ancestorIds_(dest);
    if (dAnc === null) return; // F1, fail-closed: an unresolvable destination is not a live match
    dAnc[dest.getId()] = true;
    for (var j = 0; j < cfg.protectedIds.length; j++) if (dAnc[cfg.protectedIds[j]]) return;
    for (var w = 0; w < cfg.mapProtectedIds.length; w++) if (dAnc[cfg.mapProtectedIds[w]]) return;
    liveMatches.push({ rule: rule, dest: dest });
  });
  var inStaging = parent && cfg.stagingIds[parent.getId()];
  if (liveMatches.length === 1 && (atRoot || inStaging)) {
    if (!cfg.mapApproved) {
      // Amendment 2: before the map carries his markup, the moves hold
      // at propose-only — a state (this flag), not a hope.
      return { action: 'PROPOSE', class: 'MAP-PENDING',
        reason: 'taxonomy rule ' + liveMatches[0].rule.ruleId + ' matches, but the target map ' +
          'is not yet approved (MAP_APPROVED=false) — routing holds propose-only' };
    }
    return { action: 'AUTO_MOVE', destFolder: liveMatches[0].dest,
      destLabel: liveMatches[0].rule.destinationLabel || liveMatches[0].dest.getName(),
      reason: 'taxonomy rule ' + liveMatches[0].rule.ruleId + ', exactly one match' };
  }
  if (liveMatches.length > 1) {
    return { action: 'PROPOSE', class: 'AMBIGUOUS', reason: liveMatches.length + ' taxonomy rules match' };
  }
  if (liveMatches.length === 1) {
    return { action: 'PROPOSE', class: 'FILED', reason: 'already in a folder; taxonomy suggests ' +
      (liveMatches[0].rule.destinationLabel || '') + ' (judgment call)' };
  }
  return { action: 'PROPOSE', class: 'NO-MATCH', reason: 'no taxonomy rule matches' };
}

function ruleMatches_(rule, file) {
  var m = rule.match || {}, name = file.getName();
  if (m.nameContains && m.nameContains.length) {
    var hit = m.nameContains.some(function (s) {
      return name.toLowerCase().indexOf(String(s).toLowerCase()) >= 0;
    });
    if (!hit) return false;
  }
  if (m.nameRegex) {
    try { if (!(new RegExp(m.nameRegex)).test(name)) return false; }
    catch (e) { return false; }
  }
  if (m.mimeTypes && m.mimeTypes.length && m.mimeTypes.indexOf(file.getMimeType()) < 0) return false;
  return true;
}

// ---------------------------------------------------------------- guards & helpers

/** Ancestor ID set via DriveApp parents. Returns null when unresolvable (fail-closed).
 *  Delta E: per-run memo — the same folder chain was walked once per
 *  candidate (and once per destination) with a fresh queue/seen set
 *  each time. The cache is reset at every run start (ANCESTOR_CACHE_
 *  in runJanitorMain_) and the returned set is a fresh copy, so a
 *  caller mutating it (classify_ adds the destination itself) can
 *  never pollute the memo. */
function ancestorIds_(node) {
  var id = null;
  try { id = node.getId(); } catch (e) { id = null; }
  if (id && ANCESTOR_CACHE_.hasOwnProperty(id)) {
    var cached = ANCESTOR_CACHE_[id];
    if (cached === null) return null;
    var copy = {};
    for (var k in cached) copy[k] = true;
    return copy;
  }
  try {
    var out = {}, queue = [], seen = {};
    var ps = node.getParents();
    while (ps.hasNext()) queue.push(ps.next());
    while (queue.length) {
      var f = queue.shift();
      if (seen[f.getId()]) continue;
      seen[f.getId()] = true; out[f.getId()] = true;
      var ups = f.getParents();
      while (ups.hasNext()) queue.push(ups.next());
    }
    // Store a copy, return the original: the caller (classify_) mutates
    // the returned set (it adds the destination itself before the
    // protected check), and that mutation must never reach the memo.
    // The cache-hit path above already returns a copy; this makes the
    // first call obey the same rule. (Found by differential test,
    // 2026-12-10: the first call used to return the live cached object.)
    if (id) {
      var stored = {};
      for (var k in out) stored[k] = true;
      ANCESTOR_CACHE_[id] = stored;
    }
    return out;
  } catch (e) {
    if (id) ANCESTOR_CACHE_[id] = null;
    return null;
  }
}

function firstParent_(file) {
  var ps = file.getParents();
  return ps.hasNext() ? ps.next() : null;
}

function folderHasConventionLog_(folder) {
  try {
    var files = folder.getFiles();
    while (files.hasNext()) {
      var n = files.next().getName().toLowerCase();
      for (var i = 0; i < CONVENTION_PATTERNS.length; i++) {
        if (n.indexOf(CONVENTION_PATTERNS[i]) >= 0) return true;
      }
    }
  } catch (e) { return true; } // unreadable folder -> treat as convention-held (fail-closed)
  return false;
}

function isFurniture_(file, cfg) {
  var p = firstParent_(file);
  return p && p.getId() === cfg.logFolderId;
}

function doMove_(file, destFolder) {
  file.moveTo(destFolder);
  var ps = file.getParents();
  while (ps.hasNext()) if (ps.next().getId() === destFolder.getId()) return true;
  return false;
}

// ---------------------------------------------------------------- config & logging

function loadConfig_(props) {
  var tax = { rules: [] };
  try {
    tax = JSON.parse(DriveApp.getFileById(props.getProperty(PROP_KEYS.TAXONOMY_FILE_ID))
      .getBlob().getDataAsString());
  } catch (e) { /* empty taxonomy: everything proposes NO-MATCH; safe default */ }
  var stagingIds = {};
  (tax.rules || []).forEach(function (r) { if (r.staging && r.sourceFolderId) stagingIds[r.sourceFolderId] = true; });

  // Amendment 1 inputs: the seats manifest (read-only to this script).
  var seats = [], card = null, seatFolderNames = {};
  try {
    var man = JSON.parse(DriveApp.getFileById(props.getProperty(PROP_KEYS.SEATS_FILE_ID))
      .getBlob().getDataAsString());
    (man.seats || []).forEach(function (s) {
      if (!s || !s.folderName || !s.readme) return;
      seats.push({
        seat: s.seat || s.folderName, folderName: s.folderName,
        readmeTitle: s.readme.title || 'README.md',
        readmeText: s.readme.text || '', readmeMd5: s.readme.md5 || ''
      });
      seatFolderNames[s.folderName] = true;
    });
    if (man.card && man.card.title) {
      card = { title: man.card.title, text: man.card.text || '', md5: man.card.md5 || '' };
    }
  } catch (e) { /* no manifest landed: no upkeep acts; safe default */ }

  // Amendment 2 inputs: the target-map input (approval state + zones).
  var map = { state: 'UNREADABLE', approved: false, protectedZoneIds: [] };
  try {
    var parsed = JSON.parse(DriveApp.getFileById(props.getProperty(PROP_KEYS.MAP_FILE_ID))
      .getBlob().getDataAsString());
    map = {
      state: parsed.state || 'DRAFT',
      approved: parsed.approved === true,
      protectedZoneIds: parsed.protectedZoneIds || []
    };
  } catch (e) { /* unreadable map input: MAP_APPROVED stays false; safe default */ }

  return {
    protectedIds: JSON.parse(props.getProperty(PROP_KEYS.PROTECTED_IDS) || '[]'),
    logFolderId: props.getProperty(PROP_KEYS.LOG_FOLDER_ID),
    logFileId: props.getProperty(PROP_KEYS.LOG_FILE_ID),
    proposalsFileId: props.getProperty(PROP_KEYS.PROPOSALS_FILE_ID),
    proposalsDirId: props.getProperty(PROP_KEYS.PROPOSALS_DIR_ID),
    stateFileId: props.getProperty(PROP_KEYS.STATE_FILE_ID),
    dryRun: props.getProperty(PROP_KEYS.DRY_RUN) !== 'false',
    watermark: props.getProperty(PROP_KEYS.WATERMARK),
    taxonomy: tax.rules || [],
    stagingIds: stagingIds,
    seats: seats, card: card, seatFolderNames: seatFolderNames,
    mapApproved: map.approved, mapState: map.state,
    mapProtectedIds: map.protectedZoneIds
  };
}

function logLine_(action, file, detail) {
  return JSON.stringify({
    ts: new Date().toISOString(), action: action,
    file: file ? file.getName() : null, fileId: file ? file.getId() : null,
    detail: detail || null
  });
}

function appendLog_(lines) {
  var props = PropertiesService.getScriptProperties();
  var f = DriveApp.getFileById(props.getProperty(PROP_KEYS.LOG_FILE_ID));
  var cur = f.getBlob().getDataAsString();
  f.setContent(cur + lines.join('\n') + '\n');
}

function proposal_(file, cls, reason) {
  return { file: file, cls: cls, reason: reason };
}

/** Appends proposals to the ledger; returns them numbered, in order. */
function appendProposals_(proposals, cfg) {
  if (!proposals.length) return [];
  var f = DriveApp.getFileById(cfg.proposalsFileId);
  var cur = f.getBlob().getDataAsString();
  var nums = cur.match(/^## P-(\d+)/gm) || [];
  var next = nums.length ? Number(nums[nums.length - 1].replace('## P-', '')) + 1 : 1;
  var out = cur, numbered = [];
  proposals.forEach(function (p) {
    var n = next++;
    out += '\n## P-' + n + ' · ' + p.cls + ' · PENDING\n' +
      '- file: ' + p.file.getName() + ' [' + p.file.getId() + ']\n' +
      '- reason: ' + p.reason + '\n';
    numbered.push({ num: n, cls: p.cls, name: p.file.getName(), reason: p.reason });
  });
  f.setContent(out);
  return numbered;
}

/** One marker file per proposal, titled for metadata enumeration:
 *  'P-<n> · <class> · <file name>' — the weekly digest lists proposals
 *  from these titles without reading any content. */
function createProposalMarkers_(numbered, cfg) {
  if (!numbered.length || !cfg.proposalsDirId) return;
  var dir = DriveApp.getFolderById(cfg.proposalsDirId);
  numbered.forEach(function (p) {
    var title = ('P-' + p.num + ' · ' + p.cls + ' · ' + p.name)
      .replace(/[\r\n]+/g, ' ').slice(0, 140);
    dir.createFile(title, p.reason + '\n');
  });
}

/** The run-summary marker: its title carries the cycle's janitor
 *  numbers (mode · moves · proposals · status) for the digest. */
function createRunMarker_(cfg, dry, moves, proposalCount, status) {
  var folder = DriveApp.getFolderById(cfg.logFolderId);
  var dateStr = Utilities.formatDate(new Date(), 'UTC' /* set your timezone */, 'yyyy-MM-dd');
  var title = 'run · ' + dateStr + ' · ' + (dry ? 'DRY' : 'LIVE') +
    ' · moves ' + moves + ' · proposals ' + proposalCount + ' · ' + status;
  folder.createFile(title, JSON.stringify({
    date: dateStr, mode: dry ? 'DRY' : 'LIVE',
    moves: moves, proposals: proposalCount, status: status
  }));
}

function writeState_(cfg, summary) {
  try {
    DriveApp.getFileById(cfg.stateFileId).setContent(JSON.stringify(summary, null, 2));
  } catch (e) { /* state mirror is for readability; the log is the record */ }
}

function findOrCreateFolder_(parent, name) {
  var it = parent.getFoldersByName(name);
  if (it.hasNext()) return it.next();
  return parent.createFolder(name); // setup act under his consent (furniture; see header)
}

function findOrCreateFile_(folder, name, initial) {
  var it = folder.getFilesByName(name);
  if (it.hasNext()) return it.next();
  return folder.createFile(name, initial);
}
