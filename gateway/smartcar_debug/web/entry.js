async function boot() {
  if (location.hash === "#drive") return import("./drive-entry.js?v=1");
  await import("./watch-plans.js?v=3");
  await Promise.all([import("./workbench.js?v=38"), import("./annotations.js?v=9")]);
}

boot().catch(error => {
  console.error(error);
  const feedback = document.getElementById(document.body.dataset.page === "drive" ? "drive-feedback" : "notice");
  feedback.textContent = "工作台资源未能加载，请检查网关连接后刷新页面。";
  feedback.classList.add("error");
});
