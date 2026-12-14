// Resolve old links to public signatures that now have focused reference pages.
(() => {
  const links = JSON.parse(document.getElementById("vt-reference-destinations").textContent);
  const follow = () => {
    let target;
    try {
      target = decodeURIComponent(location.hash.slice(1));
    } catch {
      return;
    }
    if (Object.hasOwn(links, target) && !document.getElementById(target)) {
      location.replace(links[target]);
    }
  };
  follow();
  addEventListener("hashchange", follow);
})();
