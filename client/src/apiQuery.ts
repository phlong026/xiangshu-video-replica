import type { components, paths } from "./generated/api";

// 旧调用方用省略表示缺省，不能把服务端可空字段扩大为允许显式 null。
export type NonNullFields<T> = { [K in keyof T]: Exclude<T[K], null> };

// 只映射请求顶层的字段名。传输层继续显式处理缺省、清空和幂等键。
type CamelKey<S extends string> = S extends `${infer Head}_${infer Tail}`
  ? `${Head}${Capitalize<CamelKey<Tail>>}`
  : S;
export type CamelFields<T> = {
  [K in keyof T as CamelKey<K & string>]: T[K];
};

type Method = "get" | "post" | "put" | "patch" | "delete";
// 工厂只接受无参数或单参数路径，保留既有 :id 写法并关联到对应操作。
type Routes<M extends Method> = {
  [P in keyof paths as paths[P][M] extends undefined
    ? never
    : P extends `${string}}${string}{${string}`
      ? never
      : P extends `${infer Prefix}/{${string}}${infer Suffix}`
        ? `${Prefix}/:id${Suffix}`
        : P]: paths[P][M];
};
export type Route<M extends Method> = keyof Routes<M>;
export type ItemPath<M extends Method> = Extract<
  Route<M>,
  `${string}/:id${string}`
>;
export type JsonBody<
  P extends Route<M>,
  M extends Method,
> = Routes<M>[P] extends {
  requestBody: { content: { "application/json": infer T } };
}
  ? T
  : never;
export type JsonResult<
  P extends Route<M>,
  M extends Method,
  Status extends number = 200 | 201,
> = Routes<M>[P] extends {
  responses: infer Responses;
}
  ? Responses[Extract<keyof Responses, Status>] extends {
      content: { "application/json": infer T };
    }
    ? T
    : never
  : never;

// 只有不需要查询参数或请求体的操作才能只传路径参数。
export type EmptyRoute<M extends Method> = {
  [P in Route<M>]: Routes<M>[P] extends {
    parameters: { query?: never };
    requestBody?: never;
  }
    ? P
    : never;
}[Route<M>];

export type EmptyItem<M extends Method> = Extract<EmptyRoute<M>, ItemPath<M>>;

type Confirmation = components["schemas"]["AdminWriteContract"];
export type ConfirmationPath<M extends "post" | "delete"> = {
  [P in Extract<
    ItemPath<M>,
    `/api/control/${string}`
  >]: Confirmation extends JsonBody<P, M>
    ? keyof JsonBody<P, M> extends keyof Confirmation
      ? P
      : never
    : never;
}[Extract<ItemPath<M>, `/api/control/${string}`>];

export function itemPath(template: string, id: string) {
  return template.replace("/:id", `/${encodeURIComponent(id)}`);
}

type GetQuery<P extends keyof paths> = NonNullable<
  NonNullable<paths[P]["get"]>["parameters"]["query"]
>;

// 公开筛选项随 GET 契约生成。仅传输层允许旧链接中的任意文本。
export type QueryFields<P extends keyof paths> = NonNullFields<GetQuery<P>>;
export type QueryOptions<P extends keyof paths> = CamelFields<QueryFields<P>>;
type Query<P extends keyof paths, Fields = GetQuery<P>> = {
  [K in keyof Fields]: NonNullable<Fields[K]> extends string
    ? string
    : Fields[K];
};

// 只序列化调用端明确列出的键。0 和 false 都是有效筛选值。
export function getPath<P extends keyof paths>(
  path: P,
  fields: Query<P>,
  emptySuffix: "" | "?" = "",
) {
  const params = new URLSearchParams();
  const values: Record<string, unknown> = fields;
  for (const key of Object.keys(values)) {
    const value = values[key];
    if (value !== undefined && value !== null && value !== "") {
      params.append(key, String(value));
    }
  }
  const query = params.toString();
  return path + (query ? `?${query}` : emptySuffix);
}

// 旧链接可带已停用的记录类型和失败分类，汇总与导出只接受共同筛选项。
export type GenerationRecordFilters = Omit<
  QueryOptions<"/api/control/generation-records/summary">,
  "statusGroup" | "recordType"
> & { recordType?: string };
export type GenerationRecordListOptions = GenerationRecordFilters &
  Pick<
    QueryOptions<"/api/control/generation-records">,
    "limit" | "offset" | "diagnostics"
  > & {
    failureCategory?: string;
  };

export function generationRecordsPath(
  view: "list" | "summary" | "csv",
  options: GenerationRecordListOptions,
) {
  // 诊断与分页只随列表发出，汇总和导出沿用相同的业务筛选。
  const list = view === "list";
  const path = list
    ? "/api/control/generation-records"
    : view === "summary"
      ? "/api/control/generation-records/summary"
      : "/api/control/generation-records.csv";
  return getPath(path, {
    limit: list ? (options.limit ?? 50) : undefined,
    offset: list ? (options.offset ?? 0) : undefined,
    user_id: options.userId,
    username: options.username,
    project_name: options.projectName,
    status: options.status,
    record_type: options.recordType,
    diagnostics: (list && options.diagnostics) || undefined,
    failure_category: list ? options.failureCategory : undefined,
    failure_phase: options.failurePhase,
    task_ref: options.taskRef,
    created_from: options.createdFrom,
    created_to: options.createdTo,
  });
}

export type AdjustmentFilters = Omit<
  QueryOptions<"/api/control/adjustments">,
  "limit" | "offset"
>;

export function adjustmentQuery(options: AdjustmentFilters) {
  return {
    actor_username: options.actorUsername,
    target_username: options.targetUsername,
    source_document_type: options.sourceDocumentType,
    created_from: options.createdFrom,
    created_to: options.createdTo,
  } satisfies Query<"/api/control/adjustments">;
}
