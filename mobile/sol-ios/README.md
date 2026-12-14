# MySol iPhone wrapper (Capacitor)

Ships the member web app in `frontend/sol` as an iPhone app, for a faster
TestFlight build while the native Swift app (`wheellsverse-sol/ios`) is
finished. It uses the same bundle id as the Swift app
(`com.wheellsverse.mysol`), so the Swift build can later replace it as an
update of the same App Store app.

Nothing in `frontend/sol` is changed. `scripts/build-www.mjs` copies it to
`www/` and, in the copy only, sets the API address, points the clean URLs
`/sol/` and `/sol/app` at their `.html` files, and adds
`native/sol-native.js`. It stops with an error if the web files no longer
match what it expects.

## First time, on the Mac

Needs Node 22+, Xcode and CocoaPods or Swift Package Manager as Capacitor 9
asks. Not done yet: the `ios/` Xcode project does not exist until step 2.

```bash
cd mobile/sol-ios
npm install
npx cap add ios          # creates ios/ ; commit it
SOL_API_URL=<base URL of the sol-api to use> npm run sync
npx cap open ios
```

In Xcode: pick the Team (the LLC's Apple developer account), add the
**Push Notifications** capability, then Run.

## Every later build

```bash
SOL_API_URL=<base URL of the sol-api to use> npm run sync
```

`SOL_API_URL` has no default. A production address also needs
`SOL_CONFIRM_PRODUCTION=yes`, which the operator adds on purpose.

## What the API needs

- `capacitor://localhost` added to `ALLOWED_ORIGINS` on the sol-api the build
  talks to. Without it every call from the app is blocked (CORS).
- For push: the `APNS_*` variables.

## What is native, and what is not

- **Push alerts**: after sign-in the app asks permission and saves the
  iPhone's token with `POST /account/devices`.
- Stripe Checkout and other outside links open in Safari (Capacitor's
  default for addresses outside the app).
- Not here: Face ID lock, Keychain login (the login stays in the web view's
  storage, as on the web), app links, an in-app delete-account screen (the
  web app has none). Apple may refuse the app under guideline 4.2 or 5.1.1(v)
  until these exist. The Swift app has Face ID, Keychain and delete account.
- Not tested on a device: this was written in a Linux session. The build
  script was run and its output checked; the app itself has never been
  opened in a simulator.
