const $ = (id) => document.getElementById(id);
let creating = false;

fetch("/api/state").then((r) => r.json()).then(({ created }) => {
  if (created) return;
  creating = true;
  $("title").textContent = "Create your password";
  $("intro").textContent = "It protects your camera and microphone. Use at least 10 characters.";
  $("password").autocomplete = "new-password";
  $("again-row").hidden = false;
  $("again").required = true;
  $("submit").textContent = "Create password";
});

$("form").addEventListener("submit", async (event) => {
  event.preventDefault();
  $("error").textContent = "";
  if (creating && $("password").value !== $("again").value) {
    $("error").textContent = "The two passwords don't match.";
    return;
  }
  $("submit").disabled = true;
  try {
    const reply = await fetch(creating ? "/api/create" : "/api/signin", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ password: $("password").value }),
    });
    if (reply.ok) return location.replace("/");
    $("error").textContent = (await reply.json()).error;
  } catch {
    $("error").textContent = "Can't reach your PC. It may be off or offline.";
  }
  $("submit").disabled = false;
});
