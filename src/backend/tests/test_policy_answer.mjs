import {strict as assert} from "node:assert";
import {readFileSync} from "node:fs";
import {test} from "node:test";
import {runInNewContext} from "node:vm";

const script = readFileSync(new URL("../apps/chat/static/chat/policy.js", import.meta.url), "utf8");
const greeting = "안녕하세요, 이수진님.";
const quote = {section_id: "a", title: "배송 규정", heading_path: "제1조 (집하)", text: "규정 원문", version_no: 1};

async function render(data, question = "반복하지 않을 질문", expected = question) {
  const nodes = new Map();
  function select(key) {
    if (!nodes.has(key)) nodes.set(key, create(key));
    return nodes.get(key);
  }
  function create(tag) {
    return {
      tag, children: [], dataset: {}, classList: {add() {}}, querySelector: select,
      append(...items) { this.children.push(...items); },
      replaceChildren() { this.children = []; },
      setAttribute() {}, removeAttribute() {}, focus() {},
      addEventListener(name, callback) { this[name] = callback; },
    };
  }
  const form = select("form");
  form.elements = {question: {value: question}, mode: {value: "auto"}, csrfmiddlewaretoken: {value: ""}};
  let sent;
  runInNewContext(script, {
    document: {querySelector: select, createElement: create}, window: {}, AbortController, URLSearchParams,
    fetch: async (_url, opts) => {
      sent = opts.body.get("question");
      return Response.json({...data, trace_url: "/admin/trace/123"});
    },
  });
  await form.submit({preventDefault() {}});
  assert.equal(sent, expected);
  assert.equal(form.elements.question.value, expected);
  assert.equal(select("[data-status]").textContent, "");
  const flatten = node => [node, ...node.children.flatMap(flatten)];
  const output = flatten(select("[data-response]"));
  assert.ok(output.every(node => !node.href && !node.textContent?.includes(form.elements.question.value)));
  return output;
}

test("verified guidance keeps its greeting and citations without repeating the question or showing a trace link", async () => {
  const output = await render({display_answer: greeting + "\n기한을 확인합니다.\n요청합니다.", details: [{}, {}], quotes: [quote]});
  assert.equal(output.filter(n => n.textContent === greeting).length, 1);
  assert.deepEqual(output.filter(n => n.tag === "li").map(n => n.textContent), ["기한을 확인합니다.", "요청합니다."]);
  assert.equal(output.find(n => n.tag === "blockquote").textContent, quote.text);
});

test("a compound result keeps one greeting, numbered items and clarification controls", async () => {
  const output = await render({greeting, parts: [
    {question: "반복하지 않을 질문", answer: "확인합니다.", quotes: [quote], status: "confirmed"},
    {question: "다음 질문", answer: "어떤 상품인가요?", quotes: [], status: "needs_clarification",
      followup: {prompt: "상품 정보를 알려 주세요."}},
  ]});
  assert.equal(output.filter(n => n.textContent === greeting).length, 1);
  assert.deepEqual(output.filter(n => n.tag === "h3").map(n => n.textContent), ["항목 1", "항목 2"]);
  assert.ok(output.some(n => n.textContent === "이 항목에 조건 추가"));
});

test("customer check is offered after a supported answer without starting a continuation", async () => {
  const data = {answer: "마지막 스캔을 확인합니다.", quotes: [quote],
    customer_check: {prompt: "주문번호를 알려주시겠어요?"}};
  const output = await render(data);
  const text = output.map(n => n.textContent);
  assert.ok(text.indexOf(data.answer) < text.indexOf(data.customer_check.prompt));
  assert.ok(text.indexOf(data.customer_check.prompt) < text.indexOf("관련 조항"));
  assert.ok(text.some(t => t?.includes("실제 번호를 입력하지")));
  assert.ok(!output.some(n => n.tag === "button"));
  const noQuote = await render({...data, quotes: []});
  assert.ok(!noQuote.some(n => n.tag === "aside"));
});

test("shared verified response renders one answer and one citation with both labels", async () => {
  const data = {answer: "배송 규정입니다.", quotes: [quote], status: "confirmed"};
  const output = await render({greeting, coverage: {confirmed: 2, total: 3}, parts: [
    data, {answer: "다시 확인해 주세요.", quotes: [], status: "unconfirmed"},
    {...data, shared_with: 1},
  ]});
  const text = output.map(n => n.textContent);
  assert.equal(text.filter(line => line === data.answer).length, 1);
  assert.equal(text.filter(line => line === quote.text).length, 1);
  assert.ok(text.includes("항목 1 · 항목 3"));
  assert.ok(text.includes("다시 확인해 주세요."));
  assert.ok(text.includes("3개 항목 중 2개 확인"));
});

test("mask policy identifiers before sending the request and retaining the question", async () => {
  const cases = JSON.parse(readFileSync(new URL("policy_identifiers.json", import.meta.url), "utf8"));
  for (const [question, expected] of cases) {
    await render({answer: "규정 안내입니다.", quotes: [quote]}, question, expected);
  }
});
