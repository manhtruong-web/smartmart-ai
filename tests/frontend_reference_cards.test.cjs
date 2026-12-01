const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

class FakeElement {
  constructor(tagName) {
    this.tagName = tagName;
    this.children = [];
    this.attributes = {};
    this.listeners = {};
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

  addEventListener(name, callback) {
    this.listeners[name] = callback;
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
const document = {
  createElement: tagName => new FakeElement(tagName),
  querySelector: selector => selector === "#chatMessages" ? messages : null,
};
const source = fs.readFileSync("frontend/app.js", "utf8");
const start = source.indexOf("function appendReferenceProducts(items) {");
const end = source.indexOf("\nfunction validatedRecipeIngredientImageUrl", start);
assert.notEqual(start, -1, "reference-card renderer exists");
assert.notEqual(end, -1, "renderer has a clear function boundary");

const appendReferenceProducts = vm.runInNewContext(
  `${source.slice(start, end)}\nappendReferenceProducts;`,
  { API: "http://localhost:8000", document, URL }
);
const renderersStart = source.indexOf("function sanitizeChatDisplayText(text) {");
const renderersEnd = source.indexOf("\nfunction shouldAutoScrollChat", renderersStart);
assert.notEqual(renderersStart, -1, "chat display sanitizer exists");
assert.notEqual(renderersEnd, -1, "chat display renderer has a clear function boundary");
const { renderMarkdown } = vm.runInNewContext(
  `${source.slice(renderersStart, renderersEnd)}\n({ renderMarkdown });`,
  {
    escapeHtml: value => String(value ?? "").replace(/[&<>"']/g, char => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#039;"
    }[char]))
  }
);
const products = Array.from({ length: 6 }, (_, index) => ({
  name: `Verified reference ${index + 1}`,
  brand: "Official brand",
  description: "Description from the official page.",
  source_url: `https://www.unilever.com/products/${index + 1}`,
  source_name: "www.unilever.com",
  kind: "external_product",
  source_type: "internet",
  ...(index < 2 ? { image_url: `https://www.unilever.com/images/${index + 1}.jpg` } : {}),
  ...(index === 0 ? { price: "123000", currency: "VND" } : {}),
}));

appendReferenceProducts(products);
assert.equal(messages.children.length, 1);
const section = messages.children[0];
const list = section.children[1];
assert.equal(list.tagName, "ol", "external products are displayed as a numbered list");
assert.equal(list.children.length, 5, "renderer caps displayed products at five");
assert.equal(list.children.filter(card => card.tagName === "li").length, 5);
assert.equal(section.children[0].textContent, "🔎 Sản phẩm tham khảo ngoài SmartMart");
assert.equal(section.children.length, 2, "external product lists contain no explanatory paragraph");
assert.equal(
  list.children.flatMap(card => card.children).filter(child => child.tagName === "a").length,
  0,
  "external cards do not display source links"
);
const images = list.children.flatMap(card => card.children).filter(child => child.tagName === "img");
assert.equal(images.length, 0, "external cards display names only");
assert.equal(
  list.children.flatMap(card => card.children).filter(child => child.tagName === "small" && child.className === "chat-reference-price").length,
  0,
  "external cards do not display price details"
);
assert.equal(
  list.children.flatMap(card => card.children).filter(child => child.tagName === "button").length,
  0,
  "external references do not offer add-to-cart controls"
);
assert.ok(list.children.every(card => card.children.length === 1), "each external card contains only its name");
assert.deepEqual(
  list.children.map(card => card.children[0].textContent),
  products.slice(0, 5).map(product => `${product.name} – ${product.brand}`),
  "external cards show the product name and brand only"
);
const sanitized = renderMarkdown(
  "Sữa tham khảo: **Ensure** https://example.com/product\n- Nguồn xác minh: hãng (https://example.com)"
);
assert.ok(sanitized.includes("Sữa tham khảo: <strong>Ensure</strong>"));
assert.ok(!sanitized.includes("https://"));
assert.ok(!sanitized.includes("Nguồn xác minh"));

assert.equal(
  renderMarkdown("Câu trả lời thứ nhất.\nÝ tiếp theo."),
  "<p>Câu trả lời thứ nhất.<br>Ý tiếp theo.</p>",
  "ordinary newline-separated lines render with a visible line break"
);
assert.equal(
  renderMarkdown(
    "**Thành phần:**\n- **Bột mì:** Thành phần chính.\n- **Nhân kem sữa:** Có đường và bột sữa."
  ),
  "<p><strong>Thành phần:</strong></p><ul><li><strong>Bột mì:</strong> Thành phần chính.</li><li><strong>Nhân kem sữa:</strong> Có đường và bột sữa.</li></ul>",
  "a separate heading and each list item render as distinct HTML blocks"
);
assert.equal(
  renderMarkdown("Đoạn mở đầu.\n\nĐoạn tiếp theo."),
  "<p>Đoạn mở đầu.</p><p>Đoạn tiếp theo.</p>",
  "paragraph breaks render as separate paragraph elements"
);
assert.equal(
  renderMarkdown(
    "Các thông tin về thành phần của Staff Bánh mì ngọt nhân sữa khác nhau: "
      + "Bột mì, nhân kem sữa, nước; Bột mì, nhân kem sữa, đường. "
      + "Chi tiết có thể khác theo phiên bản; hãy kiểm tra nhãn sản phẩm."
  ),
  "<p>Các thông tin về thành phần của Staff Bánh mì ngọt nhân sữa khác nhau:</p>"
    + "<ul><li>Bột mì, nhân kem sữa, nước;</li><li>Bột mì, nhân kem sữa, đường.</li></ul>"
    + "<p>Chi tiết có thể khác theo phiên bản; hãy kiểm tra nhãn sản phẩm.</p>",
  "inline conflicting values are displayed as separate bullets without dropping their text"
);

appendReferenceProducts(products.slice(0, 3));
assert.equal(messages.children[1].children[1].children.length, 3, "renderer shows exactly three returned products");
appendReferenceProducts([]);
assert.equal(messages.children.length, 2, "empty results do not create an empty reference section");
appendReferenceProducts([{ name: "Sản phẩm chưa rõ thương hiệu", kind: "external_product" }]);
assert.equal(
  messages.children[2].children[1].children[0].children[0].textContent,
  "Sản phẩm chưa rõ thương hiệu",
  "the renderer does not invent a brand when search data has none"
);
