    (() => {
      const toggle = document.getElementById("studioDrawerToggle");
      const drawer = document.getElementById("studioParameterDrawer");
      const close = document.getElementById("studioDrawerClose");
      if (!toggle || !drawer || !close) return;
      function setOpen(open) {
        drawer.hidden = !open;
        toggle.setAttribute("aria-expanded", String(open));
        (open ? close : toggle).focus();
      }
      toggle.addEventListener("click", () => setOpen(drawer.hidden));
      close.addEventListener("click", () => setOpen(false));
      drawer.addEventListener("keydown", (event) => {
        if (event.key !== "Escape" || event.defaultPrevented || drawer.hidden) return;
        event.preventDefault();
        event.stopPropagation();
        setOpen(false);
      });
    })();
