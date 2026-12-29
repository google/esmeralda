/**
 * Copyright 2026 Google LLC
 * Licensed under the Apache License, Version 2.0.
 *
 * Ensures every inbound partner request carries a valid W3C traceparent header
 * (00-<32-hex-trace-id>-<16-hex-parent-id>-01) before JS-Usage-Context runs and
 * before the request is forwarded to the backend agent. Preserves any valid
 * caller-supplied traceparent so distributed traces stay connected end to end.
 *
 * Uses per-request randomness (never Apigee's `system.uuid`, which is static per
 * message-processor pod and would collide across unrelated requests).
 */
(function () {
  var existing = String(context.getVariable('request.header.traceparent') || '')
    .trim()
    .toLowerCase();
  var match = existing.match(/^[0-9a-f]{2}-([0-9a-f]{32})-([0-9a-f]{16})-[0-9a-f]{2}$/);
  if (match && !/^0+$/.test(match[1]) && !/^0+$/.test(match[2])) {
    return;
  }

  function randomHex(len) {
    var out = '';
    var hex = '0123456789abcdef';
    for (var i = 0; i < len; i++) {
      out += hex.charAt(Math.floor(Math.random() * 16));
    }
    return out;
  }

  var traceId = randomHex(32);
  if (/^0+$/.test(traceId)) {
    traceId = '1' + traceId.substring(1);
  }
  var spanId = randomHex(16);
  if (/^0+$/.test(spanId)) {
    spanId = '1' + spanId.substring(1);
  }
  context.setVariable('request.header.traceparent', '00-' + traceId + '-' + spanId + '-01');
})();
