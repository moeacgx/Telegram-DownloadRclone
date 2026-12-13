(() => {
  const app = window.Telegram?.WebApp;
  app?.ready();
  app?.expand();
  const ref = new URLSearchParams(location.search).get("ref");
  const status = document.getElementById("status");
  const secretField = document.getElementById("secret");
  let busy = false;

  function showStep(name) {
    for (const element of document.querySelectorAll('[id$="-step"]')) {
      element.classList.toggle("hidden", element.id !== `${name}-step`);
    }
    document.getElementById("cancel").classList.toggle("hidden", name === "done");
  }

  function say(message, kind = "") {
    status.textContent = message;
    status.className = `status ${kind}`;
  }

  async function request(path, data = {}) {
    if (!app?.initData || !ref) throw new Error("请从 Bot 私聊中的账号登录入口重新打开。");
    const response = await fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Telegram-Init-Data": app.initData },
      body: JSON.stringify({ ref, ...data }),
      cache: "no-store",
      credentials: "omit",
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || "请求未完成");
    return result;
  }

  async function run(button, operation) {
    if (busy) {
      if (button.id === "cancel") say("当前步骤正在处理，尚未取消。请等待结果后再操作。");
      return;
    }
    busy = true;
    button.disabled = true;
    say("正在安全验证…");
    try {
      await operation();
    } catch (error) {
      say(error.message || "操作未完成，请重试。", "error");
    } finally {
      busy = false;
      button.disabled = false;
    }
  }

  document.getElementById("send").onclick = () => run(document.getElementById("send"), async () => {
    const phone = document.getElementById("phone").value.trim();
    await request("/api/login/start", { phone });
    document.getElementById("phone").value = "";
    showStep("code");
    document.getElementById("code").focus();
    say("验证码已发送。", "good");
  });

  document.getElementById("verify").onclick = () => run(document.getElementById("verify"), async () => {
    const code = document.getElementById("code").value;
    document.getElementById("code").value = "";
    const result = await request("/api/login/code", { code });
    showStep(result.status === "secret" ? "secret" : "done");
    say(result.message || "已完成。", "good");
  });

  document.getElementById("finish").onclick = () => run(document.getElementById("finish"), async () => {
    const secretValue = secretField.value;
    secretField.value = "";
    await request("/api/login/secret", { secret: secretValue });
    showStep("done");
    say("登录成功。", "good");
  });

  document.getElementById("close").onclick = () => app?.close();
  document.getElementById("cancel").onclick = () => run(document.getElementById("cancel"), async () => {
    await request("/api/login/cancel");
    document.getElementById("phone").value = "";
    document.getElementById("code").value = "";
    secretField.value = "";
    showStep("done");
    say("登录已取消，原账号未更改。");
  });

  window.addEventListener("pagehide", () => {
    document.getElementById("phone").value = "";
    document.getElementById("code").value = "";
    secretField.value = "";
  });
  if (new URLSearchParams(location.search).get("flow") === "secret") showStep("secret");
  if (!app?.initData || !ref) say("请从 Bot 私聊中的账号登录入口重新打开。", "error");
})();
