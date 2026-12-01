const GA_ID = "";  // ← your Google Analytics 4 measurement ID, e.g. "G-XXXXXXXXXX". Empty = no analytics is loaded.
/* Loaded with `defer` by index.html and _layouts/dark.html. Nothing else on the site sends visitor data
   (the footer globe on the home page is the owner's own ClustrMaps widget). */
(function () {
  if (!GA_ID) return;
  var s = document.createElement('script');
  s.async = true;
  s.src = 'https://www.googletagmanager.com/gtag/js?id=' + encodeURIComponent(GA_ID);
  document.head.appendChild(s);
  window.dataLayer = window.dataLayer || [];
  window.gtag = function () { window.dataLayer.push(arguments); };
  window.gtag('js', new Date());
  window.gtag('config', GA_ID);
})();
