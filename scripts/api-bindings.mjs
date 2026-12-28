import ts from "typescript";

// 用 FastAPI 默认 operationId 中的处理函数名绑定。重名或改名必须显式消歧。
function handlers(schema) {
  const index = new Map();
  for (const [path, methods] of Object.entries(schema.paths)) {
    for (const [method, op] of Object.entries(methods)) {
      const suffix = path.replace(/\W/g, "_") + "_" + method;
      if (!op.operationId?.endsWith(suffix)) continue;
      const name = op.operationId
        .slice(0, -suffix.length)
        .replace(/_([a-z])/g, (_, c) => c.toUpperCase());
      const body = op.requestBody?.content?.["application/json"]?.schema;
      const request = body?.$ref
        ? schema.components?.schemas?.[body.$ref.split("/").at(-1)]
        : body;
      index.set(name, index.has(name) ? null : { path, method, op, request });
    }
  }
  return index;
}

// 动词由调用方确认。服务端改名、同名改动词都必须重新审查调用意图。
const workspaceMethods = {
  workspace: "get",
  generation: "get",
  workspaceAction: "post",
  generationAction: "post",
  workspacePatch: "patch",
  workspaceDelete: "delete",
  workspaceRemove: "delete",
  discard: "post",
  discardDelete: "delete",
};
const controlMethods = {
  control: "get",
  legacyControl: "get",
  controlPost: "post",
  controlPut: "put",
  controlPatch: "patch",
  controlAction: "post",
  keyedControl: "post",
  controlForm: "post",
  controlDelete: "delete",
};

function initializer(name, route, group, admin) {
  if (!route) throw Error(`${name} 未找到唯一的服务端操作`);
  const { path, method, op, request } = route;
  const item = path.includes("{");
  const url = JSON.stringify(path.replace(/\{[^}]+\}/g, ":id"));
  const body = op.requestBody?.content?.["application/json"];
  const verb = JSON.stringify(method.toUpperCase());
  function invalid() {
    throw Error(`${group}.${name} 不支持绑定 ${method} ${path}`);
  }
  if (
    method !== (admin ? controlMethods : workspaceMethods)[group] ||
    admin !== /^\/api\/(control|admin)\//.test(path) ||
    path.split("{").length > 2 ||
    op.parameters?.some((p) => p.$ref || (p.in !== "path" && p.required)) ||
    (op.requestBody && !body)
  )
    invalid();

  const json = [200, 201, 202].some(
    (status) => op.responses[status]?.content?.["application/json"],
  );
  if (group === "workspaceRemove") {
    if (!op.responses[204] || json || !item || body) invalid();
    return `remove(${url})`;
  }
  if (!json || op.responses[204]) invalid();
  if (method === "get") {
    if (body) invalid();
    if (!item) return `${group}.get(${url})`;
    return admin ? `${group}.item(${url})` : `${group}.item(${url},"get")`;
  }
  if (admin && ["controlPost", "controlPut", "controlPatch"].includes(group)) {
    if (
      !path.startsWith("/api/control/") ||
      !op.requestBody?.required ||
      request?.properties?.confirm?.type !== "boolean" ||
      request.properties.reason?.type !== "string"
    ) invalid();
    return `${item ? "itemFields" : "fields"}(${url},"${method}")`;
  }
  if (!item) {
    if (admin || !op.requestBody?.required || !request || !["workspaceAction", "workspacePatch"].includes(group)) invalid();
    return `workspace.submit(${url},"${method}")`;
  }
  if (admin) {
    if (!body) invalid();
    if (group === "controlForm" || group === "controlDelete")
      return `form(${url},${verb})`;
    return `action(${url},${group === "keyedControl"})`;
  }
  if (group === "discard" || group === "discardDelete") {
    if (body) invalid();
    return `discard(${url},${verb})`;
  }
  if ((method === "patch" && !body) || (method === "delete" && body)) invalid();
  const transport = group === "generationAction" ? "generation" : "workspace";
  return `${transport}.${body ? "write" : "item"}(${url},"${method}")`;
}

// 只生成当前入口显式导出的调用，避免把管理操作打入客户包。
export function bindings(schema, source, admin) {
  const domain = admin ? "Control" : "Workspace";
  const groups = Object.keys(admin ? controlMethods : workspaceMethods);
  const routes = handlers(schema);
  const selected = new Map(groups.map((group) => [group, new Map()]));
  const transports = new Set();
  const file = ts.createSourceFile("api.ts", source, ts.ScriptTarget.Latest);
  for (const statement of file.statements) {
    if (
      !ts.isVariableStatement(statement) ||
      !statement.modifiers?.some((m) => m.kind === ts.SyntaxKind.ExportKeyword)
    )
      continue;
    for (const { initializer: call } of statement.declarationList
      .declarations) {
      if (
        !call ||
        !ts.isCallExpression(call) ||
        !ts.isPropertyAccessExpression(call.expression)
      )
        continue;
      const group = call.expression.expression.getText(file);
      if (!selected.has(group)) continue;
      const name = call.expression.name.text;
      const value = initializer(name, routes.get(name), group, admin);
      transports.add(value.split(/[.(]/, 1)[0]);
      selected.get(group).set(name, `${name}: ${value}`);
    }
  }
  const properties = Array.from(
    selected,
    ([group, members]) => `${group}: { ${[...members.values()].join(",")} }`,
  );
  return `import type { ${domain}Bindings } from "../api${admin ? ".admin" : ""}";
    export function bind${domain}({ ${[...transports].join(",")} }: ${domain}Bindings) {
      return { ${properties.join(",")} };
    }`;
}
