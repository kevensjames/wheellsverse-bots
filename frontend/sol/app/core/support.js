// MySol: core/support.js
// Classic script, loaded after core/features.js by the sign-in page, the reset page,
// the public pages, Privacy and Terms.
//
// THE ONE PLACE for MySol's support address. It is a placeholder until the owner
// picks an address that somebody reads. To show it: write it here, then turn on
// SOL_FEATURES.support_address. While either is missing, nothing about support shows.
const SOL_SUPPORT_EMAIL = 'SUPPORT-ADDRESS-NOT-CHOSEN-YET';

// Elements marked data-support appear; links inside marked data-support-link get the address.
function showSupportAddress() {
  const ready = featureOn('support_address') && /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(SOL_SUPPORT_EMAIL);
  document.querySelectorAll('[data-support]').forEach((el) => { el.hidden = !ready; });
  if (!ready) return;
  document.querySelectorAll('[data-support-link]').forEach((a) => {
    a.href = 'mailto:' + SOL_SUPPORT_EMAIL;
    a.textContent = SOL_SUPPORT_EMAIL;
  });
}
showSupportAddress();
