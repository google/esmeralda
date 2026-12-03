/**
 * Copyright 2026 Google LLC
 * Licensed under the Apache License, Version 2.0.
 *
 * Checks the run origin headers an agent factory run sends with each model call, after
 * JS-Authorize-LLM-Call has resolved the verified caller (llmgw.caller.principal / .workload).
 *
 * Only factory callers are checked: principals listed in the kvm `caller_teams` entry
 * ("<principal>=<team>/<cost centre>|<cost centre>/<owner team>,..."), compiled from the catalog's
 * principal_teams rows. Every other caller is exempt and untouched.
 *
 * The payer is never read from a header: `billing.team` is the catalog team of the verified
 * service account. The declared X-Esmeralda-Billed-Team must equal it, the declared
 * X-Esmeralda-Cost-Center must be one of the team's cost centres (absent: the team default), and
 * the run headers must be well formed. The kvm `run_origin_mode` entry decides what a mismatch does:
 *   off      no check, no billing / run fields (the default when the entry is missing)
 *   flag     the call goes through; the usage record says billing.status = rejected_would_be
 *   enforce  the call is refused (llmgw.denied.reason = run_origin_rejected -> 403), unless an
 *            earlier policy already denied it
 *
 * Sets llmgw.caller.team / .owner_team (caller.team / workload.team in the usage record, in every
 * mode), usage.billing_fields and usage.run_fields (JSON fragments for ML-interaction: empty or
 * ending with a comma), llmgw.run_origin.status / .reason and llmgw.run.conversation (the run id,
 * recorded as gen_ai.conversation.id). AM-Strip-Caller-Credentials removes the headers before
 * the call reaches Vertex AI. Never reads the request body.
 */
(function () {
  var HEADER = 'request.header.X-Esmeralda-';
  var NAME = /^[a-z0-9][a-z0-9_.-]{0,127}$/;
  var RUN_ID = /^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/;
  var ORIGIN = /^(ui|cli|api|schedule|trigger(:[a-z0-9][a-z0-9_.-]{0,62})?)$/;
  var ISSUE = /^[A-Za-z0-9][A-Za-z0-9._:\/#-]{0,127}$/;
  // run field -> [header, pattern]. initiated_by is an email, a service account or an id.
  var RUN_FIELDS = [
    ['origin', 'Origin', ORIGIN],
    ['initiated_by', 'Initiated-By', /^[^\u0000-\u001f\u007f-\u009f]{1,256}$/],
    ['root_run', 'Root-Run', RUN_ID],
    ['run', 'Run', RUN_ID],
    ['parent_run', 'Parent-Run', RUN_ID],
    ['agent', 'Agent', NAME],
    ['issue', 'Issue', ISSUE],
    ['scion_project', 'Scion-Project', RUN_ID]
  ];

  function str(name) {
    var value = context.getVariable(name);
    return value == null ? '' : String(value).replace(/^\s+|\s+$/g, '');
  }

  function q(value) {
    return JSON.stringify(String(value));
  }

  // "<principal>=<team>/<cc>|<cc>/<owner>" entries; the principal may hold any character but ',' and '='.
  function lookup(spec, principal) {
    var entries = spec.split(',');
    for (var i = 0; i < entries.length && principal; i++) {
      var entry = entries[i].replace(/^\s+|\s+$/g, '');
      var eq = entry.lastIndexOf('=');
      if (eq > 0 && entry.substring(0, eq) === principal) {
        var parts = entry.substring(eq + 1).split('/');
        var centres = (parts[1] || '').split('|');
        var valid = [];
        for (var c = 0; c < centres.length; c++) {
          if (NAME.test(centres[c])) {
            valid.push(centres[c]);
          }
        }
        if (NAME.test(parts[0] || '')) {
          return { team: parts[0], costCenters: valid, owner: NAME.test(parts[2] || '') ? parts[2] : '' };
        }
      }
    }
    return null;
  }

  var mode = str('llmgw.run_origin_mode').toLowerCase();
  if (mode !== 'flag' && mode !== 'enforce') {
    mode = 'off';
  }
  var principal = str('llmgw.caller.principal');
  var entry = lookup(str('llmgw.caller_teams'), principal);

  context.setVariable('llmgw.caller.team', entry ? entry.team : '');
  context.setVariable('llmgw.caller.owner_team', entry ? entry.owner : '');
  context.setVariable('usage.billing_fields', '');
  context.setVariable('usage.run_fields', '');
  context.setVariable('llmgw.run.conversation', '');
  context.setVariable('llmgw.run_origin.status', entry ? (mode === 'off' ? 'off' : '') : 'exempt');
  context.setVariable('llmgw.run_origin.reason', '');
  if (!entry || mode === 'off') {
    return;
  }

  var reason = '';
  function fail(why) {
    if (!reason) {
      reason = why;
    }
  }

  var payer = str(HEADER + 'Billed-Team');
  if (!payer) {
    fail('payer_missing');
  } else if (!NAME.test(payer)) {
    fail('attribution_malformed');
  } else if (payer !== entry.team) {
    fail('payer_mismatch');
  }

  var defaultCenter = entry.costCenters.length ? entry.costCenters[0] : '';
  var costCenter = defaultCenter;
  var defaulted = true;
  var declaredCenter = str(HEADER + 'Cost-Center');
  if (declaredCenter) {
    if (entry.costCenters.indexOf(declaredCenter) !== -1) {
      costCenter = declaredCenter;
      defaulted = false;
    } else {
      fail('cost_center_invalid');
    }
  }

  var run = {};
  var runParts = [];
  for (var f = 0; f < RUN_FIELDS.length; f++) {
    var value = str(HEADER + RUN_FIELDS[f][1]);
    if (!value) {
      continue;
    }
    if (RUN_FIELDS[f][2].test(value)) {
      run[RUN_FIELDS[f][0]] = value;
      runParts.push(q(RUN_FIELDS[f][0]) + ':' + q(value));
    } else {
      fail('attribution_malformed');
    }
  }
  if (!run.run && !run.root_run) {
    fail('run_missing');
  }
  var workload = str('llmgw.caller.workload');
  if (run.agent && workload && run.agent !== workload) {
    fail('agent_mismatch');
  }

  var status = reason ? (mode === 'enforce' ? 'rejected' : 'rejected_would_be') : 'catalog_checked';
  var billing = '"team":' + q(entry.team);
  if (costCenter) {
    billing += ',"cost_center":' + q(costCenter) + ',"cost_center_defaulted":' + (defaulted ? 'true' : 'false');
  }
  billing += ',"status":' + q(status) + ',"source":"principal"';
  if (reason) {
    billing += ',"reason":' + q(reason);
  }
  context.setVariable('usage.billing_fields', '"billing":{' + billing + '},');
  context.setVariable('usage.run_fields', runParts.length ? '"run":{' + runParts.join(',') + '},' : '');
  context.setVariable('llmgw.run.conversation', run.run || run.root_run || '');
  context.setVariable('llmgw.run_origin.status', status);
  context.setVariable('llmgw.run_origin.reason', reason);

  if (mode === 'enforce' && reason && !str('llmgw.denied.reason')) {
    context.setVariable('llmgw.denied.reason', 'run_origin_rejected');
  }
})();
