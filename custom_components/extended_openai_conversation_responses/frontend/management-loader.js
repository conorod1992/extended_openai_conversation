// This is the first module Home Assistant loads. Keep it free of static imports.
const tag = "extended-openai-management-panel";
function notice(message) {
  if (customElements.get(tag)) return;
  customElements.define(tag, class extends HTMLElement {
    connectedCallback() {
      if (this.shadowRoot) return;
      const text = document.createElement("p");
      text.setAttribute("role", "alert");
      text.style.cssText = "padding:24px;color:var(--primary-text-color,inherit);line-height:1.5";
      text.textContent = "Extended OpenAI Management: " + message;
      this.attachShadow({mode:"open"}).appendChild(text);
    }
  });
}

if (!Object.hasOwn || !String.prototype.replaceAll || !Array.prototype.at ||
    !Element.prototype.replaceChildren || !Promise.allSettled) {
  notice("Update your browser or Android System WebView, or open Home Assistant in a current Chrome, Firefox or Safari, then reload this page.");
} else {
  import("./management-panel.js").catch(() => {
    notice("The panel could not load. Check your connection, update your browser and reload Home Assistant.");
  });
}
