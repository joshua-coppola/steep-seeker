// The mountain rankings' compare form (templates/rankings.jinja): caps the
// ticked mountains at two -- /compare only reads the first two ?m= params,
// so a third would be silently dropped -- and keeps the bar's hint and
// button in step with how many are ticked. With one ticked, Compare still
// works: /compare opens its picker with that mountain filled in.
(function () {
    const form = document.getElementById("compare-form");
    const button = document.getElementById("compare-button");
    const hint = document.getElementById("compare-hint");
    if (!form || !button || !hint) {
        return;
    }
    const MAX = 2;
    const boxes = Array.from(form.querySelectorAll(".compare-check"));

    function update() {
        const count = boxes.filter((box) => box.checked).length;
        for (const box of boxes) {
            box.disabled = !box.checked && count >= MAX;
        }
        button.disabled = count === 0;
        button.textContent = count ? `Compare (${count}/${MAX})` : "Compare";
        hint.textContent =
            count === 0 ? "Tick two mountains to compare them"
            : count === 1 ? "Tick one more, or press compare to pick the other yourself"
            : "Ready to compare";
    }

    form.addEventListener("change", update);
    // the back button can restore the page (and its ticks) from the cache
    // without rerunning this script
    window.addEventListener("pageshow", update);
    update();
})();
