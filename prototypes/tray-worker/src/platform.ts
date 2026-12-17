// The subset of Workers bindings this service uses. Also serves as the
// contract for the local SQLite and object-store test adapters.
export interface QueryResult<T = unknown> {
  results: T[];
  meta: { changes: number; rows_read?: number; rows_written?: number };
}
export interface Statement {
  bind(...values: (string | number | null)[]): Statement;
  first<T>(): Promise<T | null>;
  all<T>(): Promise<QueryResult<T>>;
  run(): Promise<QueryResult>;
}
export interface Database {
  prepare(sql: string): Statement;
  batch(statements: Statement[]): Promise<QueryResult[]>;
}
export interface Bucket {
  put(key: string, value: ReadableStream<Uint8Array> | Uint8Array, options: { sha256: string }): Promise<unknown>;
  get(key: string, options?: { range: { offset: number; length: number } }):
    Promise<{ body: ReadableStream<Uint8Array> } | null>;
  head(key: string): Promise<unknown | null>;
  delete(keys: string[]): Promise<void>;
}
export interface Env {
  DB: Database;
  TRAY: Bucket;
  PERIMETER: { limit(options: { key: string }): Promise<{ success: boolean }> };
  ACCOUNTS: Env["PERIMETER"];
  PASSPHRASE_PEPPER?: string;
  RELAY_BASE?: string;
  STOP?: string;
  USAGE_STOP?: string;
  ADMIN_KEYS?: string;
  TOMBSTONE_PRIVATE_JWK?: string;
}
export interface Context {
  waitUntil(promise: Promise<unknown>): void;
}
declare global {
  class FixedLengthStream {
    constructor(length: number);
    readable: ReadableStream<Uint8Array>;
    writable: WritableStream<Uint8Array>;
  }
}
