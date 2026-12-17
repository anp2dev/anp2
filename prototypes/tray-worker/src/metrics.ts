import type { Database, QueryResult, Statement } from "./platform.js";

// Preserve the D1 adapter contract while reading the rows D1 billed for
// sampled requests and every scheduled invocation. Keep content out of logs.
export function measureD1(database: Database) {
  let queries = 0, rowsRead = 0, rowsWritten = 0;
  let measured = false;
  const inspect = <T>(result: QueryResult<T>) => {
    if (result.meta.rows_read !== undefined && result.meta.rows_written !== undefined) {
      measured = true;
      rowsRead += result.meta.rows_read;
      rowsWritten += result.meta.rows_written;
    }
    return result;
  };
  const underlying = new WeakMap<Statement, Statement>();
  const wrap = (statement: Statement): Statement => {
    const all = async <T>() => {
      queries++;
      return inspect(await statement.all<T>());
    };
    const wrapper: Statement = {
      all,
      async first<T>() { return (await all<T>()).results[0] ?? null; },
      async run() {
        queries++;
        return inspect(await statement.run());
      },
      bind(...values) { return wrap(statement.bind(...values)); },
    };
    underlying.set(wrapper, statement);
    return wrapper;
  };

  const db: Database = {
    prepare(sql) { return wrap(database.prepare(sql)); },
    async batch(statements) {
      queries++;
      return (await database.batch(statements.map(statement => underlying.get(statement) ?? statement))).map(inspect);
    },
  };
  return {
    db,
    log(route: string) {
      if (measured) console.log("tray D1 usage", JSON.stringify({
        route, queries, rows_read: rowsRead, rows_written: rowsWritten,
      }));
    },
  };
}
