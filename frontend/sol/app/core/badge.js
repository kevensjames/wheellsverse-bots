// SOL member app — core/badge.js
// "Powered by SOL · Wheellsverse" attribution badge (the Tally loop): every
// circle page, invite card, and payout notice carries SOL branding, so the
// artifact members forward to friends is the marketing. The badge is hidden
// when the circle's OWNER is SOL Premium — badge removal is a Premium perk.
// Visibility is driven by the group payload flag `owner_is_premium`; when the
// flag is absent (the backend does not supply it yet) the badge shows, which
// is the safe default: branding may only disappear for a Premium owner.
// Badge copy is attribution only — it sits next to no payout promise.
const SolBadge = (() => {
  const MEDIA = { circle_page: 1, invite: 1, payout_confirmation: 1 };
  function poweredBy(opts) {
    const o = opts || {};
    if (o.ownerIsPremium) return '';
    const medium = MEDIA[o.medium] ? o.medium : 'circle_page';
    const href = 'https://wheellsverse.com/sol?utm_source=sol_badge&utm_medium=' + medium;
    return '<a class="sol-badge" href="' + href + '" target="_blank" rel="noopener noreferrer" aria-label="Powered by SOL by Wheellsverse">'
      + '<img class="sol-badge__mark" src="/sol/assets/sol-mark.svg" alt="" width="22" height="22">'
      + '<span class="sol-badge__txt"><span class="sol-badge__pre">Powered by</span>'
      + '<span class="sol-badge__name"><strong>SOL</strong> · Wheellsverse</span></span></a>';
  }
  return { poweredBy };
})();
