import type { Env, SiteBucket } from "./platform.js";
import { isHtml } from "./protocol.js";

export const bucketFor = (env: Env, path: string) => isHtml(path) ? env.SITES : env.STATIC;

export async function deletePrefix(bucket: SiteBucket, prefix: string) {
  let cursor: string | undefined;
  do {
    const page = await bucket.list({ prefix, cursor });
    if (page.objects.length) await bucket.delete(page.objects.map(object => object.key));
    cursor = page.truncated ? page.cursor : undefined;
  } while (cursor);
}
