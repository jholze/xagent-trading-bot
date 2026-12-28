/**
 * Decide whether the live dashboard must reload the capped server snapshot
 * instead of appending WebSocket nodes_added payloads.
 */

export function clientNeedsSnapshot({
  messageType,
  clientCount,
  clientRevision,
  clientMaxNodes,
  incomingCount,
  serverNodeCount,
  serverRevision,
  serverMaxNodes,
} = {}) {
  if (messageType === "cortex_sync") return true;
  const nextCount = Number(clientCount || 0) + Number(incomingCount || 0);
  if (serverNodeCount != null && Number(serverNodeCount) !== nextCount) return true;
  const cap = serverMaxNodes != null ? Number(serverMaxNodes) : Number(clientMaxNodes || 0);
  if (cap > 0 && nextCount > cap) return true;
  if (
    serverRevision != null &&
    clientRevision != null &&
    Number(serverRevision) > Number(clientRevision) + Math.max(1, Number(incomingCount || 0))
  ) {
    return true;
  }
  return false;
}

export function cortexHitIndices(nodes, hits, fallbackIndices) {
  const list = Array.isArray(nodes) ? nodes : [];
  const byId = new Map();
  list.forEach((n, idx) => {
    if (n && n.id) byId.set(n.id, idx);
  });
  if (Array.isArray(hits) && hits.length) {
    const mapped = [];
    for (const h of hits) {
      if (h && h.id && byId.has(h.id)) mapped.push(byId.get(h.id));
      else if (h && h.i != null && h.i >= 0 && h.i < list.length) mapped.push(h.i);
    }
    return mapped;
  }
  return (fallbackIndices || []).filter((i) => i >= 0 && i < list.length);
}
