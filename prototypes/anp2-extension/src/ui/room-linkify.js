// `escapedHtml` is already escaped by the caller, so the only HTML introduced
// here is this fixed button markup. Slugs are deliberately limited to the room
// grammar before being used as text or an attribute.
export function linkifyRooms(escapedHtml) {
  return String(escapedHtml).replace(
    /(^|[\s()\[\]{}（）［］｛｝])#([a-z0-9-]{2,64})\b(?![a-z0-9.-])/g,
    (_, prefix, slug) => `${prefix}<button class="roomlink" data-goroom="${slug}">#${slug}</button>`,
  );
}
