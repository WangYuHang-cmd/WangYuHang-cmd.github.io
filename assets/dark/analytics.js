const GA_ID = "G-P9SBZJGNN8";  // ← your Google Analytics 4 measurement ID, e.g. "G-XXXXXXXXXX". Empty = no analytics is loaded.
/* Loaded with `defer` by index.html, _layouts/dark.html and the nine project pages (<page>/index.html).
   GA4 web stream "PersonalWebsite". Nothing else on the site sends visitor data (the footer globe on the
   home page is the owner's own ClustrMaps widget). The OpenLKA mirror script strips this tag for openlka.github.io. */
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
