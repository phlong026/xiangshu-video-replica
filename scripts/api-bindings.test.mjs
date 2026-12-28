import assert from "node:assert/strict";
import { test } from "node:test";
import { bindings } from "./api-bindings.mjs";

const path = "/api/rows/{row_id}";
const json = { content: { "application/json": {} } };

function route(url = path, method = "get", overrides = {}) {
  return {
    [url]: {
      [method]: {
        operationId: "handle_row" + url.replace(/\W/g, "_") + "_" + method,
        responses: { 200: json },
        ...overrides,
      },
    },
  };
}

function generate(paths, group = "workspace", admin = false) {
  return bindings(
    { paths },
    `export const load = ${group}.handleRow("失败");`,
    admin,
  );
}

test("单参读操作跟随服务端路径，可以省略可选查询，不能静默变成写入", () => {
  const get = route("/api/new/{id}", "get", {
    parameters: [{ in: "query", required: false }],
  });
  assert.match(generate(get), /workspace\.item\("\/api\/new\/:id"/);
  assert.throws(() => generate(route(path, "delete")));
  assert.throws(() => generate(get, "workspaceAction"));
});

test("重名、找不到、跨权限、额外参数及不支持的请求体必须停止生成", () => {
  for (const paths of [
    {},
    { ...route(), ...route("/api/other") },
    route("/api/control/rows"),
    route("/api/admin/rows"),
    route("/api/rows/{id}/items/{item}"),
    route(path, "get", { parameters: [{ in: "query", required: true }] }),
    route(path, "get", { requestBody: { content: { "text/plain": {} } } }),
  ])
    assert.throws(() => generate(paths));
  assert.throws(() => generate(route(), "control", true));
});

test("204 不解析 JSON，管理写入必须保留显式确认模式", () => {
  const remove = route(path, "delete", { responses: { 204: {} } });
  assert.match(generate(remove, "workspaceRemove"), /remove\(/);
  assert.throws(() => generate(remove, "discard"));
  const post = route("/api/control/rows/{id}", "post", { requestBody: json });
  assert.match(generate(post, "keyedControl", true), /action\(.*true\)/);
  assert.throws(() => generate(post, "control", true));
});

test("直接写入绑定请求体和权限域，拒绝缺失或不兼容的签名", () => {
  const url = "/api/control/rows";
  const schema = {type:"object",properties:{confirm:{type:"boolean"},reason:{type:"string"}}};
  const body = { requestBody: {required:true,content:{"application/json":{schema}}} };
  assert.throws(() => generate(route(url, "put", {requestBody:json}), "controlPut", true));
  assert.throws(() => generate(route(url, "put", {requestBody:{...body.requestBody, required:false}}), "controlPut", true));
  assert.throws(() => generate(route(url, "put", {requestBody:{required:true,content:{"application/json":{schema:{type:"object"}}}}}), "controlPut", true));
  assert.match(generate(route(url, "put", body), "controlPut", true), /fields\(.*"put"\)/);
  assert.match(generate(route("/api/rows", "post", body), "workspaceAction"), /workspace\.submit\(/);
  assert.throws(() => generate(route(url, "put"), "controlPut", true));
  assert.throws(() => generate(route(url, "patch", body), "controlPut", true));
  assert.throws(() => generate(route("/api/rows", "put", body), "controlPut", true));
  assert.throws(() => generate(route(url, "post", body), "workspaceAction"));
  assert.throws(() => generate(route(url, "put", { ...body, parameters: [{in:"header", required: true}] }), "controlPut", true));
  assert.throws(() => generate(route("/api/rows", "post"), "workspaceAction"));
});

test("异步对账接受 202 和可选 JSON 体", () => {
  const accepted = route(path, "post", {
    requestBody: json,
    responses: { 202: json },
  });
  assert.match(generate(accepted, "workspaceAction"), /workspace\.write\(/);
});

test("变更写入动词或混合空响应和 JSON 成功响应时停止生成", () => {
  for (const [group, wrong] of [
    ["workspaceAction", "delete"],
    ["workspaceDelete", "post"],
    ["generationAction", "delete"],
    ["discard", "delete"],
    ["discardDelete", "post"],
    ["controlForm", "delete"],
    ["controlDelete", "post"],
    ["workspacePatch", "post"],
    ["workspaceAction", "patch"],
  ]) {
    const admin = group.startsWith("control");
    const url = admin ? "/api/control/rows/{id}" : path;
    const options =
      admin || group === "workspacePatch" || wrong === "patch"
        ? { requestBody: json }
        : {};
    assert.throws(
      () => generate(route(url, wrong, options), group, admin),
      /不支持绑定/,
    );
  }
  const mixed = route(path, "delete", { responses: { 200: json, 204: {} } });
  assert.throws(() => generate(mixed, "workspaceRemove"));
  assert.throws(() => generate(mixed, "workspaceDelete"));
});
