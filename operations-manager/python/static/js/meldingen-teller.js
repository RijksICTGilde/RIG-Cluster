/* Refresh the bell's count every minute while the tab is visible, and right away when the
 * tab becomes visible again.
 */
(function () {
    var INTERVAL = 60000;

    function refresh() {
        if (document.hidden || typeof htmx === "undefined") {
            return;
        }
        var bell = document.getElementById("meldingen-teller");
        if (bell) {
            htmx.trigger(bell, "zad-meldingen-ververs");
        }
    }

    setInterval(refresh, INTERVAL);
    document.addEventListener("visibilitychange", function () {
        if (!document.hidden) {
            refresh();
        }
    });
})();
