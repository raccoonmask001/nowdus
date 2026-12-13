// A guide's page: a link on each heading, and the section in view marked in "On this page".
import { $$, copy, icon } from "/assets/site.js";

for (const h of $$(".prose h2[id], .prose h3[id]")) {
  const a = document.createElement("a");
  a.className = "h-anchor";
  a.href = `#${h.id}`;
  a.setAttribute("aria-label", `Link to ${h.textContent}`);
  a.innerHTML = icon("link");
  a.onclick = (e) => { e.preventDefault(); history.replaceState(null, "", a.href); copy(location.href, "Link copied"); h.scrollIntoView(); };
  h.appendChild(a);
}

const toc = new Map($$(".docs-toc a").map((a) => [decodeURIComponent(a.hash.slice(1)), a]));
if (toc.size && "IntersectionObserver" in window) {
  const seen = new Set();
  const mark = () => {
    const first = $$(".prose h2[id], .prose h3[id]").find((h) => seen.has(h.id));
    for (const [id, a] of toc) a.classList.toggle("on", first?.id === id);
  };
  const io = new IntersectionObserver((entries) => {
    for (const e of entries) e.isIntersecting ? seen.add(e.target.id) : seen.delete(e.target.id);
    mark();
  }, { rootMargin: "-70px 0px -60% 0px" });
  for (const h of $$(".prose h2[id], .prose h3[id]")) io.observe(h);
}
