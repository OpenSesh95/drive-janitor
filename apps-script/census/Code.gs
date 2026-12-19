/*
 * Drive Census & Duplicate Reporter (read-only) — Apps Script original.
 * Enumerates Drive metadata, reports duplicates/orphans/protected trees.
 * Configure PROTECTED_FOLDER_NAMES + the baseline gate below for your
 * Drive before use. The Python port lives in ../../src/drive_janitor.py.
 */

// ---- Gate constants (printed tolerance; design §6) ----
var BASELINE_TOTAL = 0; // set from your first census to arm the gate
var BASELINE_FOLDERS = 0;
var BASELINE_INSTANT = '9999-12-31T23:59:59Z'; // split: existed-at-baseline vs created-after
var PRE_FLOOR = 0;           // baseline items -2% once configured
var FOLDER_LOW = 0;          // baseline folders -2% once configured
var FOLDER_HIGH = 1000000000; // baseline folders +2% once configured
var FOLDER_MIME = 'application/vnd.google-apps.folder';
// NOTE: shared + modifiedDate were fetched by the pre-fix revision and
// read by no consumer; they are dropped here so each page is smaller.
// The corpus is unchanged: the query is what defines it.
var LIST_FIELDS = 'nextPageToken,items(id,title,mimeType,fileSize,md5Checksum,parents,createdDate)';

// ---- Streaming constants (OOM fix, 2026-12-10) ----
var CENSUS_PAGE_SIZE = 500;              // items per Drive.Files.list page
var CENSUS_CHECKPOINT_EVERY_PAGES = 5;   // checkpoint cadence, in pages
var CENSUS_CHECKPOINT_MAX_AGE_MS = 8 * 24 * 3600 * 1000; // older checkpoints are discarded
// (MITYA F2 cure: 24 h defeated the weekly resume cadence — a checkpoint
// left by a failed Sunday 15:00 run was 7 days old at the next scheduled
// run and was discarded, so resume only ever fired for a manual re-run.
// 8 days covers the weekly gap with a day of slack. Counterweight, named:
// Drive page tokens can expire; the replay verification (token recurrence
// + items/total/bytes match) governs, and a stale token fails the replay
// and restarts clean — an old checkpoint can cost a re-enumeration, never
// a wrong census.)
var LIST_CAP_ORPHANS = 50;               // orphans printed/stored per class
var LIST_CAP_ROOT_LOOSE = 80;            // loose-at-root stored (digest lists 50)
var LIST_CAP_OUTSIDE = 50;               // outside-structure printed
var LIST_CAP_DROPS = 25;                 // front-door drops printed per seat

// ---- Front-door config (optional shared drop folders) ----
// Ships empty; add your own seats: {seat, folderName, readmeTitle, readmeMd5}.
var FRONT_DOOR_SEATS = [];
var FRONT_DOOR_CARD = { title: 'Front Door — Card.md', md5: '' };

// ---- Target-map input, as landed in this project (Amendment 2) ----
// Desk-landed config (structure folder IDs + protected-zone IDs + state),
// the same landing discipline as the seats manifest — the census script
// itself reads no file's content for the map. Until the structure lands,
// the outside-structure flag class prints NOT COMPUTED with this state.
var MAP_INPUT = { state: 'NOT-LANDED', structureIds: [], protectedZoneIds: [] };

// ---------------------------------------------------------------- runs

/** Sunday 15:00 CT trigger target + manual first (gate) run, first half.
 *  Computes the census and stores its aggregates for the evening digest.
 *  Sends nothing — the cycle's one email is the digest's. An error is
 *  stored for the digest's failure line and rethrown (fails loudly in
 *  the Executions page); there is no retry — the next cycle is the
 *  resume, per the failure discipline. A checkpoint left by the failed
 *  run lets the next run resume mid-enumeration instead of restarting. */
function runCensus() {
  var props = PropertiesService.getScriptProperties();
  try {
    var r = analyze_(censusStream_('CENSUS_CK'));
    props.setProperty('CENSUS_CURR', JSON.stringify(aggregates_(r)));
    props.setProperty('CENSUS_CURR_LOOSE', JSON.stringify(looseList_(r)));
    props.deleteProperty('CENSUS_ERROR');
  } catch (e) {
    props.setProperty('CENSUS_ERROR', JSON.stringify({
      ts: new Date().toISOString(), message: String((e && e.message) || e)
    }));
    throw e;
  }
}

/** Sunday 18:00 CT trigger target — after the janitor's window.
 *  Composes and sends the cycle's ONE email from metadata-visible
 *  signals only, then promotes this cycle's aggregates to PREV. */
function runWeeklyDigest() {
  var props = PropertiesService.getScriptProperties();
  var now = new Date();
  var windowStart = props.getProperty('DIGEST_LAST_TS') ||
    new Date(now.getTime() - 7 * 24 * 3600 * 1000).toISOString();
  var body, total = 0, propCount = 0;
  try {
    var st = censusStream_('DIGEST_CK');
    var r = analyze_(st);
    var built = buildDigest_(r, st.records, st.byId, props, windowStart);
    body = built.body; total = r.total; propCount = built.propCount;
    props.setProperty('CENSUS_PREV', JSON.stringify(aggregates_(r)));
    props.setProperty('CENSUS_PREV_LOOSE', JSON.stringify(looseList_(r)));
    props.setProperty('CENSUS_CURR', JSON.stringify(aggregates_(r)));
    props.setProperty('CENSUS_CURR_LOOSE', JSON.stringify(looseList_(r)));
  } catch (e) {
    body = digestFailureBody_(props, e);
  }
  props.setProperty('DIGEST_LAST_TS', now.toISOString());
  // The project's one and only mail dispatch (grant term: one call site).
  MailApp.sendEmail(Session.getEffectiveUser().getEmail(),
    'Drive Weekly — ' + Utilities.formatDate(now, 'UTC' /* set your timezone */, 'yyyy-MM-dd') +
    ' — N=' + total + ' · proposals ' + propCount, body);
}

/**
 * Creates the weekly triggers (census Sun 15:00 CT, digest Sun 18:00 CT;
 * slot ruled by I&A, Addendum 4). Run once at setup; safe to re-run —
 * existing triggers for both handlers are cleared first, so a second
 * run can never stack a duplicate trigger (Gate F1 cure, 2026-12-05).
 * His one consent click covers the scripts AND their triggers.
 * No extra scope.
 */
function setupInstallTrigger() {
  var triggers = ScriptApp.getProjectTriggers();
  for (var i = 0; i < triggers.length; i++) {
    var h = triggers[i].getHandlerFunction();
    if (h === 'runCensus' || h === 'runWeeklyDigest') {
      ScriptApp.deleteTrigger(triggers[i]);
    }
  }
  ScriptApp.newTrigger('runCensus').timeBased()
    .onWeekDay(ScriptApp.WeekDay.SUNDAY).atHour(15).create();
  ScriptApp.newTrigger('runWeeklyDigest').timeBased()
    .onWeekDay(ScriptApp.WeekDay.SUNDAY).atHour(18).create();
}

// ------------------------------------------------- streaming enumeration

/** Fresh stream state. The only large structure is `records` — one slim
 *  record per item (id/title/mime/size/md5/created/parents). Everything
 *  else is counters or capped lists. `byId` holds the SAME record
 *  references (no second copy) for O(1) lookup. */
function newStreamState_() {
  return {
    records: [], byId: {},
    total: 0, nPre: 0, nNew: 0, bytes: 0, folderCount: 0, mimeCounts: {},
    md5Acc: {}, probAcc: {}, protectedRoots: {}
  };
}

/** One page folded into the stream state. The page array is released by
 *  the caller after this returns; nothing here retains full API items. */
function foldPage_(st, pageItems) {
  for (var i = 0; i < pageItems.length; i++) {
    var it = pageItems[i];
    st.total++;
    var size = Number(it.fileSize || 0);
    if (it.createdDate && it.createdDate <= BASELINE_INSTANT) st.nPre++; else st.nNew++;
    st.mimeCounts[it.mimeType] = (st.mimeCounts[it.mimeType] || 0) + 1;
    if (it.fileSize) st.bytes += size;
    var isFolder = it.mimeType === FOLDER_MIME;
    if (isFolder) {
      st.folderCount++;
      var t = (it.title || '');
      if (PROTECTED_FOLDER_NAMES.indexOf(t.toLowerCase()) !== -1) st.protectedRoots[it.id] = t;
    } else if (it.md5Checksum) {
      var a = st.md5Acc[it.md5Checksum] || (st.md5Acc[it.md5Checksum] = { n: 0, max: 0, sum: 0 });
      a.n++; if (size > a.max) a.max = size; a.sum += size;
    } else {
      var key = (it.title || '') + '|' + (it.fileSize || '') + '|' + it.mimeType;
      st.probAcc[key] = (st.probAcc[key] || 0) + 1;
    }
    var parents = [];
    (it.parents || []).forEach(function (p) { parents.push({ id: p.id, isRoot: !!p.isRoot }); });
    var rec = {
      id: it.id, title: it.title || '', mime: it.mimeType,
      size: size, md5: it.md5Checksum || '', created: it.createdDate || '', parents: parents
    };
    st.records.push(rec);
    st.byId[rec.id] = rec;
  }
}

/** Streams Drive.Files.list pages, folding each page into st.
 *  startToken: resume token or null. stopToken: halt when a page's
 *  nextToken equals it (replay mode) or null for a full pass.
 *  onPage(nextToken, pagesDone, st) is called after each page.
 *  Returns {token, pages, items, stoppedAtToken}. */
function streamPages_(st, startToken, stopToken, onPage) {
  var token = startToken, pages = 0, items = 0, stoppedAtToken = false;
  do {
    var resp = Drive.Files.list({
      q: 'trashed = false',
      fields: LIST_FIELDS,
      maxResults: CENSUS_PAGE_SIZE,
      pageToken: token
    });
    var pageItems = resp.items || [];
    foldPage_(st, pageItems);
    items += pageItems.length;
    pages++;
    token = resp.nextPageToken || null;
    if (onPage) onPage(token, pages, st);
    if (stopToken !== null && token === stopToken) { stoppedAtToken = true; break; }
  } while (token);
  return { token: token, pages: pages, items: items, stoppedAtToken: stoppedAtToken };
}

/** Full streaming census, mirroring the baseline sweep's query semantics.
 *  Checkpoints (pageToken + scalars) are written every
 *  CENSUS_CHECKPOINT_EVERY_PAGES pages under `checkpointKey`. A run that
 *  finds a fresh checkpoint replays pages 0..token into a fresh state —
 *  rebuilding the counters and the slim index from the listing itself —
 *  then continues from the token. The replay is verified (pages walked,
 *  items folded, totals must match the checkpoint); on any mismatch the
 *  checkpoint is discarded and the enumeration restarts from page 0.
 *  The checkpoint is deleted on success. */
function censusStream_(checkpointKey) {
  var props = PropertiesService.getScriptProperties();
  var ck = readCheckpoint_(props, checkpointKey);
  var st = newStreamState_();
  var token = null, pages = 0;
  if (ck) {
    var rep = streamPages_(st, null, ck.token, null);
    if (rep.stoppedAtToken && rep.pages <= ck.pages + 1 && rep.items === ck.items &&
        st.total === ck.total && st.bytes === ck.bytes) {
      token = ck.token; pages = ck.pages;
    } else {
      // Listing moved under us (or the token never recurred): restart clean.
      st = newStreamState_();
      props.deleteProperty(checkpointKey);
    }
  }
  streamPages_(st, token, null, function (nextToken, pagesDone, st2) {
    pages++;
    if (nextToken !== null && pages % CENSUS_CHECKPOINT_EVERY_PAGES === 0) {
      writeCheckpoint_(props, checkpointKey, nextToken, pages, st2);
    }
  });
  props.deleteProperty(checkpointKey);
  return st;
}

function readCheckpoint_(props, key) {
  try {
    var raw = props.getProperty(key);
    if (!raw) return null;
    var ck = JSON.parse(raw);
    if (!ck || ck.v !== 1 || !ck.token) return null;
    if (Date.now() - new Date(ck.ts).getTime() > CENSUS_CHECKPOINT_MAX_AGE_MS) return null;
    return ck;
  } catch (e) { return null; }
}

function writeCheckpoint_(props, key, token, pages, st) {
  try {
    props.setProperty(key, JSON.stringify({
      v: 1, token: token, pages: pages, items: st.total,
      total: st.total, nPre: st.nPre, nNew: st.nNew, bytes: st.bytes,
      folderCount: st.folderCount, mimeCounts: st.mimeCounts,
      ts: new Date().toISOString()
    }));
  } catch (e) { /* a failed checkpoint write must not fail the census */ }
}

// ------------------------------------------------------------------ census

/** Derives every reported figure from the streamed state. No structure
 *  here holds full item lists: duplicate/probable groups are counters,
 *  orphan/loose/outside lists are capped, ancestor questions go through
 *  memoized folder-ancestor sets. */
function analyze_(st) {
  var records = st.records, byId = st.byId;
  var memo = {}; // folder id -> ancestor-id set, memoized per run
  var i, rec;
  // Orphans: decidable only once the whole id set is known (post-pass).
  var orphansNoParent = [], orphansDangling = [];
  var nNoParent = 0, nDangling = 0;
  for (i = 0; i < records.length; i++) {
    rec = records[i];
    var parents = rec.parents;
    if (parents.length === 0) {
      nNoParent++;
      if (orphansNoParent.length < LIST_CAP_ORPHANS) orphansNoParent.push({ id: rec.id, title: rec.title });
    } else {
      var resolves = false;
      for (var p = 0; p < parents.length; p++) {
        if (parents[p].isRoot || byId[parents[p].id]) { resolves = true; break; }
      }
      if (!resolves) {
        nDangling++;
        if (orphansDangling.length < LIST_CAP_ORPHANS) orphansDangling.push({ id: rec.id, title: rec.title });
      }
    }
  }
  // Protected-tree counts: an item counts when a protected root is among
  // its ancestors (the root folder itself is not counted in its own
  // tree, as before — ancestors are parents, not self).
  var protCounts = {};
  for (var pid in st.protectedRoots) protCounts[pid] = 0;
  for (i = 0; i < records.length; i++) {
    rec = records[i];
    for (var pr in st.protectedRoots) {
      if (hasAncestor_(rec, pr, byId, memo) !== false) protCounts[pr]++;
    }
  }
  // Duplicate / probable-duplicate stats from the folded counters.
  var dupGroups = 0, dupFiles = 0, dupBytes = 0;
  for (var md5 in st.md5Acc) {
    var a = st.md5Acc[md5];
    if (a.n >= 2) { dupGroups++; dupFiles += a.n; dupBytes += (a.sum - a.max); }
  }
  var probGroups = 0, probFiles = 0;
  for (var pk in st.probAcc) {
    if (st.probAcc[pk] >= 2) { probGroups++; probFiles += st.probAcc[pk]; }
  }
  var gatePass = (st.nPre >= PRE_FLOOR) &&
    (st.folderCount >= FOLDER_LOW && st.folderCount <= FOLDER_HIGH);
  var fd = frontDoor_(records, byId);
  return {
    dateStr: Utilities.formatDate(new Date(), 'UTC' /* set your timezone */, 'yyyy-MM-dd'),
    total: st.total, nPre: st.nPre, nNew: st.nNew,
    folderCount: st.folderCount,
    bytes: st.bytes, mimeCounts: st.mimeCounts,
    dupGroupCount: dupGroups, dupFiles: dupFiles, dupBytes: dupBytes,
    probGroupCount: probGroups, probFiles: probFiles,
    orphansNoParent: orphansNoParent, orphansNoParentCount: nNoParent,
    orphansDangling: orphansDangling, orphansDanglingCount: nDangling,
    protectedRoots: st.protectedRoots, protCounts: protCounts,
    gatePass: gatePass,
    frontDoor: fd,
    flags: flags_(records, byId, st.protectedRoots, fd, memo)
  };
}

/** True when targetId is an ancestor of rec, false when it is not, null
 *  when the ancestry cannot be resolved. Callers treat null as inside
 *  (fail-closed): an unresolvable ancestry is never used to clear a
 *  protected tree, an exemption, or a structure membership. */
function hasAncestor_(rec, targetId, byId, memo) {
  var parents = rec.parents, sawNull = false;
  for (var i = 0; i < parents.length; i++) {
    if (parents[i].id === targetId) return true;
    if (parents[i].isRoot) continue;
    var set = folderAncestors_(parents[i].id, byId, memo, {});
    // MITYA F5 cure: the old code returned null on the FIRST unresolvable
    // parent even if a later parent would have resolved the question,
    // over-counting protected trees and over-exempting flags (safe
    // direction, but reporting-conservative). All parents are now
    // checked: true wins, null is reported only if no parent resolved.
    if (set === null) { sawNull = true; continue; }
    if (set[targetId]) return true;
  }
  return sawNull ? null : false;
}

/** Ancestor-id set of a folder, memoized per run. Cycle-safe: a cycle
 *  returns null (unresolvable, fail-closed) and is never memoized.
 *  A parent id absent from the census has no known ancestors ({}). */
function folderAncestors_(folderId, byId, memo, visiting) {
  if (memo[folderId]) return memo[folderId];
  if (visiting[folderId]) return null;
  visiting[folderId] = true;
  var set = {};
  var rec = byId[folderId];
  if (rec) {
    for (var i = 0; i < rec.parents.length; i++) {
      var p = rec.parents[i];
      if (p.isRoot) continue;
      set[p.id] = true;
      var pSet = folderAncestors_(p.id, byId, memo, visiting);
      if (pSet === null) { delete visiting[folderId]; return null; }
      for (var k in pSet) set[k] = true;
    }
  }
  delete visiting[folderId];
  memo[folderId] = set;
  return set;
}

// ------------------------------------------------------- front door (A1)

/** The front-door section: per manifest seat — folder present, drops
 *  (metadata enumeration), README currency (md5Checksum vs the manifest
 *  hash) — plus the shared card and drift against the canonical
 *  structure. Metadata only; nothing is opened. */
function frontDoor_(records, byId) {
  function atRoot(rec) { return rec.parents.some(function (p) { return p.isRoot; }); }
  var seats = [], drift = [], seatFolderIds = {};
  FRONT_DOOR_SEATS.forEach(function (seat) {
    var named = records.filter(function (rec) {
      return rec.mime === FOLDER_MIME && rec.title === seat.folderName;
    });
    var rootOnes = named.filter(atRoot);
    var entry = {
      seat: seat.seat, folderName: seat.folderName, present: rootOnes.length > 0,
      drops: [], dropsCount: 0, readmeState: 'NO FOLDER', readmeTitle: seat.readmeTitle
    };
    if (named.length && !rootOnes.length) {
      drift.push('seat folder exists away from root (not the seat of record): ' + seat.folderName);
    }
    if (rootOnes.length > 1) drift.push('duplicate seat folders at root: ' + seat.folderName + ' x' + rootOnes.length);
    if (rootOnes.length) {
      var folder = rootOnes[0];
      seatFolderIds[folder.id] = true;
      var readme = null;
      // Children of the seat folder, by parent id (post-pass: the folder
      // id is known only once the whole index is streamed).
      records.forEach(function (rec) {
        var isChild = rec.parents.some(function (p) { return p.id === folder.id; });
        if (!isChild) return;
        if (rec.mime !== FOLDER_MIME && rec.title === seat.readmeTitle) readme = rec;
        else {
          entry.dropsCount++;
          if (entry.drops.length < LIST_CAP_DROPS) entry.drops.push(rec);
        }
      });
      if (!readme) { entry.readmeState = 'MISSING'; drift.push('README missing: ' + seat.folderName); }
      else if (!readme.md5) entry.readmeState = 'UNVERIFIABLE (no hash)';
      else if (readme.md5 === seat.readmeMd5) entry.readmeState = 'CURRENT';
      else { entry.readmeState = 'STALE'; drift.push('README stale: ' + seat.folderName); }
    } else {
      drift.push('seat folder missing: ' + seat.folderName);
    }
    seats.push(entry);
  });
  records.forEach(function (rec) {
    if (rec.mime === FOLDER_MIME && atRoot(rec) && rec.title.indexOf('Front Door — ') === 0) {
      var known = FRONT_DOOR_SEATS.some(function (s) { return s.folderName === rec.title; });
      if (!known) drift.push('unexpected front-door folder at root: ' + rec.title);
    }
  });
  var cardItem = null;
  records.forEach(function (rec) {
    if (rec.mime !== FOLDER_MIME && rec.title === FRONT_DOOR_CARD.title && atRoot(rec)) cardItem = rec;
  });
  var card = { title: FRONT_DOOR_CARD.title, present: !!cardItem, state: 'MISSING' };
  if (cardItem) {
    card.state = !cardItem.md5 ? 'UNVERIFIABLE (no hash)' :
      (cardItem.md5 === FRONT_DOOR_CARD.md5 ? 'CURRENT' : 'STALE');
    if (card.state === 'STALE') drift.push('shared card stale: ' + FRONT_DOOR_CARD.title);
  } else {
    drift.push('shared card missing: ' + FRONT_DOOR_CARD.title);
  }
  return { seats: seats, card: card, drift: drift, seatFolderIds: seatFolderIds };
}

// ------------------------------------------------------------ flags (A2)

/** Orphan flags. The exemption precedes the flagging itself: an item
 *  inside a protected tree (your configured hold list) or a map protected
 *  zone is never flagged and never listed here. Root-loose is
 *  unconditional; outside-structure computes only when the map's
 *  structure has been landed in MAP_INPUT. */
function flags_(records, byId, protectedRoots, fd, memo) {
  var furnitureId = null;
  records.forEach(function (rec) {
    if (rec.mime === FOLDER_MIME && rec.title === 'Drive Janitor' &&
        rec.parents.some(function (p) { return p.isRoot; })) furnitureId = rec.id;
  });
  var structure = {};
  for (var sid in fd.seatFolderIds) structure[sid] = true;
  if (furnitureId) structure[furnitureId] = true;
  MAP_INPUT.structureIds.forEach(function (id) { structure[id] = true; });
  var zones = {};
  MAP_INPUT.protectedZoneIds.forEach(function (id) { zones[id] = true; });
  function exempt(rec) {
    if (protectedRoots[rec.id] || zones[rec.id]) return true;
    for (var pid in protectedRoots) {
      if (hasAncestor_(rec, pid, byId, memo) !== false) return true;
    }
    for (var zid in zones) {
      if (hasAncestor_(rec, zid, byId, memo) !== false) return true;
    }
    return false;
  }
  var rootLoose = [], rootLooseCount = 0, outside = [], outsideCount = 0;
  records.forEach(function (rec) {
    if (rec.mime === FOLDER_MIME) return;
    if (exempt(rec)) return;
    var isRoot = rec.parents.some(function (p) { return p.isRoot; });
    if (isRoot) {
      if (rec.title === FRONT_DOOR_CARD.title) return; // the card is structure
      rootLooseCount++;
      if (rootLoose.length < LIST_CAP_ROOT_LOOSE) rootLoose.push(rec);
      return;
    }
    if (MAP_INPUT.structureIds.length) {
      var inside = false;
      for (var s in structure) {
        if (hasAncestor_(rec, s, byId, memo) !== false) { inside = true; break; }
      }
      if (!inside) {
        outsideCount++;
        if (outside.length < LIST_CAP_OUTSIDE) outside.push(rec);
      }
    }
  });
  return {
    rootLoose: rootLoose, rootLooseCount: rootLooseCount,
    outside: MAP_INPUT.structureIds.length ? outside : null,
    outsideCount: MAP_INPUT.structureIds.length ? outsideCount : null,
    mapState: MAP_INPUT.state,
    furnitureId: furnitureId
  };
}

// ------------------------------------------------------------- reporting

function aggregates_(r) {
  return {
    ts: new Date().toISOString(), total: r.total, folderCount: r.folderCount,
    bytes: r.bytes, dupGroups: r.dupGroupCount, dupFiles: r.dupFiles,
    probGroups: r.probGroupCount,
    orphansNoParent: r.orphansNoParentCount, orphansDangling: r.orphansDanglingCount,
    gatePass: r.gatePass,
    seatsPresent: r.frontDoor.seats.filter(function (s) { return s.present; }).length,
    frontDoorDrift: r.frontDoor.drift.length,
    rootLooseCount: r.flags.rootLooseCount,
    outsideCount: r.flags.outsideCount
  };
}

function looseList_(r) {
  return r.flags.rootLoose.slice(0, 80).map(function (f) {
    return { id: f.id, title: f.title };
  });
}

function frontDoorLines_(fd) {
  var L = [];
  fd.seats.forEach(function (s) {
    L.push('  ' + s.folderName + ': ' + (s.present ? 'PRESENT' : 'ABSENT') +
      ' · README ' + s.readmeState + ' · drops ' + s.dropsCount);
    s.drops.slice(0, 25).forEach(function (d) {
      L.push('    - ' + d.title + ' [' + (d.size || 0) + ' B · ' + d.mime + ']');
    });
  });
  L.push('  ' + fd.card.title + ': ' + (fd.card.present ? fd.card.state : 'MISSING'));
  if (fd.drift.length) {
    L.push('  DRIFT vs the canonical structure (the seats manifest):');
    fd.drift.forEach(function (d) { L.push('    ! ' + d); });
  } else {
    L.push('  DRIFT: none');
  }
  return L;
}

function flagLines_(fl) {
  var L = [];
  L.push('  Loose at root: ' + fl.rootLooseCount);
  fl.rootLoose.slice(0, 50).forEach(function (f) { L.push('    - ' + f.title + ' [' + f.id + ']'); });
  if (fl.outside === null) {
    L.push('  Outside the target-map structure: NOT COMPUTED — map state ' +
      fl.mapState + ' (structure not landed in this project)');
  } else {
    L.push('  Outside the target-map structure (map state ' + fl.mapState + '): ' + fl.outsideCount);
    fl.outside.slice(0, 50).forEach(function (f) { L.push('    - ' + f.title + ' [' + f.id + ']'); });
  }
  L.push('  Exempt, never flagged, contents not listed: protected trees · ' +
    'the map\'s protected zones.');
  return L;
}

function renderReport_(r) {
  var L = [];
  L.push('DRIVE CENSUS — ' + r.dateStr + ' (metadata only; nothing opened, nothing written)');
  L.push('');
  L.push('TOTALS');
  L.push('  Live items (trashed = false): ' + r.total);
  L.push('  Folders: ' + r.folderCount + '   Bytes (metadata): ' + r.bytes);
  L.push('  Existed at baseline instant: ' + r.nPre + '   Created after: ' + r.nNew);
  L.push('');
  L.push('TEST GATE vs CONFIGURED BASELINE (' + BASELINE_TOTAL + ' items incl. ' + BASELINE_FOLDERS + ' folders)');
  L.push('  N_pre >= ' + PRE_FLOOR + ': ' + r.nPre + ' -> ' + (r.nPre >= PRE_FLOOR ? 'OK' : 'MISS'));
  L.push('  Folders in [' + FOLDER_LOW + ', ' + FOLDER_HIGH + ']: ' + r.folderCount +
    ' -> ' + (r.folderCount >= FOLDER_LOW && r.folderCount <= FOLDER_HIGH ? 'OK' : 'MISS'));
  L.push('  Delta account: N_total - baseline = ' + (r.total - BASELINE_TOTAL) +
    '  |  N_new - (baseline - N_pre) = ' + (r.nNew - (BASELINE_TOTAL - r.nPre)));
  L.push('  GATE: ' + (r.gatePass ? 'PASSED' : 'NOT PASSED — write mode stays locked'));
  L.push('');
  L.push('DUPLICATES (md5Checksum groups): ' + r.dupGroupCount +
    ' groups, ' + r.dupFiles + ' files, ' + r.dupBytes + ' bytes in extra copies');
  L.push('PROBABLE DUPLICATES (no hash; title+size+type): ' +
    r.probGroupCount + ' groups, ' + r.probFiles + ' files');
  L.push('');
  L.push('ORPHANS');
  L.push('  No parent: ' + r.orphansNoParentCount);
  r.orphansNoParent.slice(0, 50).forEach(function (f) { L.push('    - ' + f.title + ' [' + f.id + ']'); });
  L.push('  Dangling parent (parent not in census): ' + r.orphansDanglingCount);
  r.orphansDangling.slice(0, 50).forEach(function (f) { L.push('    - ' + f.title + ' [' + f.id + ']'); });
  L.push('');
  L.push('PROTECTED TREES (counted only; never touched)');
  for (var pid in r.protectedRoots) {
    L.push('  ' + r.protectedRoots[pid] + ': ' + r.protCounts[pid] + ' items');
  }
  L.push('');
  L.push('FRONT DOOR (canonical structure: the seats manifest)');
  L = L.concat(frontDoorLines_(r.frontDoor));
  L.push('');
  L.push('FLAGS — NO ORPHANS (Amendment 2)');
  L = L.concat(flagLines_(r.flags));
  L.push('');
  L.push('BY TYPE');
  Object.keys(r.mimeCounts).sort().forEach(function (m) { L.push('  ' + m + ': ' + r.mimeCounts[m]); });
  return L.join('\n');
}

// --------------------------------------------------------------- digest

/** Composes the weekly email body from the fresh census + the janitor's
 *  furniture markers (titles and timestamps are metadata) + last cycle's
 *  stored aggregates. Sources are labeled per line: marker-reported vs
 *  census-observed. Content this project cannot read prints as a limit. */
function buildDigest_(r, records, byId, props, windowStart) {
  var L = [];
  L.push('DRIVE WEEKLY — ' + r.dateStr);
  L.push('The cycle\'s one email: census Sun 15:00 CT · janitor Sun 16:30 CT · ' +
    'this digest after the janitor window. Proposals surface here, at the ' +
    'Sunday review — never as mid-week pings.');
  L.push('');
  var prev = null;
  try { prev = JSON.parse(props.getProperty('CENSUS_PREV') || 'null'); } catch (e) { prev = null; }
  L.push('CENSUS DELTAS');
  if (prev) {
    L.push('  Items: ' + prev.total + ' -> ' + r.total + ' (' + (r.total - prev.total) + ')');
    L.push('  Folders: ' + prev.folderCount + ' -> ' + r.folderCount +
      ' (' + (r.folderCount - prev.folderCount) + ')');
    L.push('  Bytes (metadata): ' + prev.bytes + ' -> ' + r.bytes);
    L.push('  Duplicate groups: ' + prev.dupGroups + ' -> ' + r.dupGroupCount +
      ' · Orphans (no parent / dangling): ' + prev.orphansNoParent + '/' + prev.orphansDangling +
      ' -> ' + r.orphansNoParentCount + '/' + r.orphansDanglingCount);
  } else {
    L.push('  First digest cycle — no prior census stored; deltas start next week.');
  }
  L.push('');
  L.push('TEST GATE: ' + (r.gatePass ? 'PASSED' : 'NOT PASSED — write mode stays locked') +
    ' (N_pre ' + r.nPre + ' · folders ' + r.folderCount + ')');
  L.push('');
  L.push('FRONT DOOR');
  L = L.concat(frontDoorLines_(r.frontDoor));
  L.push('');
  L.push('FLAGS — NO ORPHANS (Amendment 2)');
  L = L.concat(flagLines_(r.flags));
  L.push('');
  // The janitor's furniture markers, enumerated by parent + title.
  var fid = r.flags.furnitureId, runMarkers = [], propMarkers = [];
  if (fid) {
    var propDirId = null;
    records.forEach(function (rec) {
      var isChild = rec.parents.some(function (p) { return p.id === fid; });
      if (!isChild) return;
      if (rec.mime === FOLDER_MIME && rec.title === 'proposals') propDirId = rec.id;
      if (rec.mime !== FOLDER_MIME && rec.title.indexOf('run · ') === 0 &&
          rec.created && rec.created > windowStart) runMarkers.push(rec);
    });
    if (propDirId) {
      records.forEach(function (rec) {
        var isChild = rec.parents.some(function (p) { return p.id === propDirId; });
        if (isChild && rec.created && rec.created > windowStart) propMarkers.push(rec);
      });
    }
    runMarkers.sort(function (a, b) { return a.created < b.created ? -1 : 1; });
    propMarkers.sort(function (a, b) { return a.created < b.created ? -1 : 1; });
  }
  L.push('JANITOR — AS ITS MARKERS REPORT (furniture artifact titles; metadata)');
  if (!fid) {
    L.push('  Drive Janitor furniture folder not found in the census — the janitor has not been staged yet.');
  } else if (!runMarkers.length) {
    L.push('  No janitor run summary observed in this cycle\'s window — if the run ' +
      'failed or never fired, this line is its print; check the janitor\'s Executions page.');
  } else {
    runMarkers.forEach(function (m) { L.push('  ' + m.title); });
  }
  L.push('');
  L.push('JANITOR — CENSUS-OBSERVED (last cycle\'s loose files, re-read this cycle)');
  var prevLoose = [];
  try { prevLoose = JSON.parse(props.getProperty('CENSUS_PREV_LOOSE') || '[]'); } catch (e) { prevLoose = []; }
  if (!prevLoose.length) {
    L.push('  No loose-at-root files were recorded last cycle.');
  } else {
    var filed = 0, still = 0, gone = 0;
    prevLoose.forEach(function (e0) {
      var cur = byId[e0.id];
      if (!cur) { gone++; L.push('  - no longer live: ' + e0.title); return; }
      var home = null;
      cur.parents.forEach(function (p) {
        if (!p.isRoot && byId[p.id]) home = byId[p.id].title;
      });
      if (home) { filed++; L.push('  - filed: ' + e0.title + ' -> ' + home); }
      else still++;
    });
    L.push('  Of ' + prevLoose.length + ' recorded loose: ' + filed + ' filed · ' +
      still + ' still loose · ' + gone + ' no longer live.');
  }
  L.push('');
  L.push('PROPOSALS BATCHED FOR THE SUNDAY REVIEW (' + propMarkers.length + ')');
  L.push('Enumerated from the janitor\'s proposal markers (number · class · file, ' +
    'from marker titles). Reasons live in proposals.md in the Drive Janitor folder.');
  propMarkers.forEach(function (m) { L.push('  ' + m.title); });
  L.push('');
  L.push('FAILURES & LIMITS');
  var cerr = null;
  try { cerr = JSON.parse(props.getProperty('CENSUS_ERROR') || 'null'); } catch (e) { cerr = null; }
  if (cerr && cerr.ts > windowStart) {
    L.push('  Census run (15:00) errored: ' + cerr.message + ' — figures above are ' +
      'the digest\'s own fresh enumeration. No retry was attempted; the next cycle resumes.');
  }
  L.push('  A failed or quota-cut janitor run resumes next cycle and prints in that ' +
    'week\'s email (its run marker carries FAILED or PARTIAL); nothing retries in a ' +
    'loop and nothing reaches for the owner mid-week.');
  L.push('  Limit, named: per-move reasons and proposal reasons are file content and ' +
    'do not ride this email within the granted scopes. The artifacts of record are ' +
    'execution-log.jsonl and proposals.md in the Drive Janitor folder; this email ' +
    'carries their enumerable metadata only.');
  return { body: L.join('\n'), propCount: propMarkers.length };
}

function digestFailureBody_(props, err) {
  var prev = null;
  try { prev = JSON.parse(props.getProperty('CENSUS_CURR') || 'null'); } catch (e) { prev = null; }
  var L = [];
  L.push('DRIVE WEEKLY — digest enumeration FAILED');
  L.push('  Error: ' + String((err && err.message) || err));
  if (prev) {
    L.push('  Last stored census (' + prev.ts + '): items ' + prev.total +
      ' · folders ' + prev.folderCount + ' · gate ' + (prev.gatePass ? 'PASSED' : 'NOT PASSED'));
  } else {
    L.push('  No stored census exists yet.');
  }
  L.push('  No retry was attempted; the next cycle resumes. The janitor\'s own ' +
    'record is execution-log.jsonl in the Drive Janitor folder.');
  return L.join('\n');
}
