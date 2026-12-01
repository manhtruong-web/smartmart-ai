const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

class FakeElement {
  constructor(tagName) {
    this.tagName = tagName;
    this.children = [];
    this.attributes = {};
    this.parentNode = null;
    this.textContent = "";
    this.className = "";
  }

  appendChild(child) {
    child.parentNode = this;
    this.children.push(child);
    return child;
  }

  append(...children) {
    children.forEach(child => this.appendChild(child));
  }

  setAttribute(name, value) {
    this.attributes[name] = String(value);
  }

  remove() {
    if (this.parentNode) {
      this.parentNode.children = this.parentNode.children.filter(child => child !== this);
      this.parentNode = null;
    }
  }

  get childElementCount() {
    return this.children.length;
  }
}

const messages = new FakeElement("div");
const welcome = new FakeElement("div");
const document = {
  createElement: tagName => new FakeElement(tagName),
  querySelector: selector => selector === "#chatMessages" ? messages : welcome,
};
const source = fs.readFileSync("frontend/app.js", "utf8");
const start = source.indexOf("function appendThinkingIndicator(text) {");
const end = source.indexOf("\nfunction appendFollowUpQuestions", start);
assert.notEqual(start, -1, "typing indicator renderer exists");
assert.notEqual(end, -1, "typing indicator renderer has a clear function boundary");

const appendThinkingIndicator = vm.runInNewContext(
  `${source.slice(start, end)}\nappendThinkingIndicator;`,
  { document, shouldAutoScrollChat: () => false }
);
const indicator = appendThinkingIndicator("SmartMart AI đang soạn câu trả lời");
assert.equal(indicator.className, "message bot-message thinking-message");
assert.equal(indicator.attributes.role, "status");
assert.equal(indicator.attributes["aria-label"], "SmartMart AI đang soạn câu trả lời");
assert.equal(messages.children.length, 1);
const content = indicator.children[1];
assert.equal(content.children.length, 1, "the bubble contains only the animated dots");
const dots = content.children[0];
assert.equal(dots.className, "thinking-dots");
assert.equal(dots.attributes["aria-hidden"], "true");
assert.equal(dots.children.length, 3, "the indicator contains exactly three dots");
assert.equal(content.textContent, "", "no status sentence is visibly printed");

indicator.remove();
assert.equal(messages.children.length, 0, "the indicator can be removed when the request ends");
