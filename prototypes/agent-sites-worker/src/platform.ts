import type { Database } from "../../tray-worker/src/platform.js";

export interface Stored {
  size: number;
  customMetadata?: Record<string, string>;
}
export interface SiteBucket {
  put(key: string, value: ReadableStream<Uint8Array> | Uint8Array, options: {
    sha256: string;
    httpMetadata: { contentType: string; cacheControl: string };
    customMetadata: Record<string, string>;
  }): Promise<Stored>;
  get(key: string, options?: { range: { offset: number; length: number } }):
    Promise<Stored & { body: ReadableStream<Uint8Array> } | null>;
  head(key: string): Promise<Stored | null>;
  delete(keys: string | string[]): Promise<void>;
  list(options: { prefix: string; cursor?: string }): Promise<
    { objects: { key: string }[] } & ({ truncated: false } | { truncated: true; cursor: string })>;
}

export interface Env {
  DB: Database;
  SITES: SiteBucket;
  STATIC: SiteBucket;
  VIEWS?: { writeDataPoint(data: { indexes: string[]; blobs: string[] }): void };
  PERIMETER?: { limit(options: { key: string }): Promise<{ success: boolean }> };
  ACCOUNTS?: Env["PERIMETER"];
  STOP?: string;
  USAGE_STOP?: string;
  SERVE_STOP?: string;
  ADMIN_KEYS?: string;
  AUTOMATION_IPS?: string;
  CF_ZONE_ID?: string;
  CF_CACHE_PURGE_TOKEN?: string;
  PAGE_CHANGES_TOKEN?: string;
}

export interface Sources { profile: string; relay: string; purgeEndpoint?: string }
export const production: Sources = { profile: "https://anp2.com", relay: "https://anp2.com/api" };

declare global {
  class HTMLRewriter {
    on(selector: string, handlers: { element(element: HtmlElement): void }): this;
    onDocument(handlers: { end(element: HtmlAppend): void }): this;
    transform(response: Response): Response;
  }
  interface HtmlAppend { append(content: string, options: { html: boolean }): void }
  interface HtmlElement extends HtmlAppend {
    prepend(content: string, options: { html: boolean }): void;
    remove(): void;
    getAttribute(name: string): string | null;
    setAttribute(name: string, value: string): void;
  }
}
