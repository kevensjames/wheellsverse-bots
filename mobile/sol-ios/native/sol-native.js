// MySol iPhone wrapper: the native layer. Loaded last on the sign-in page and
// the app page, only inside the Capacitor build (scripts/build-www.mjs adds it).
//
// Push alerts: once a member is signed in, ask permission, get this iPhone's
// token from Apple and save it with POST /account/devices. The API sends
// through APNs once its APNS_* settings are filled in.
(function () {
  'use strict';
  var cap = window.Capacitor;
  if (!cap || !cap.isNativePlatform || !cap.isNativePlatform()) return;
  var push = cap.Plugins && cap.Plugins.PushNotifications;
  if (!push) return;

  var SAVED_KEY = 'sol_native_push_saved';

  function memberToken() {
    try { return localStorage.getItem('sol_token'); } catch (e) { return null; }
  }

  // `API` is the constant the web app declares (index.html, core/state.js).
  function saveDevice(deviceToken) {
    var bearer = memberToken();
    if (!bearer || typeof API === 'undefined') return;
    // One save per sign-in and token: the API treats repeats as a refresh.
    var mark = deviceToken + '|' + bearer.slice(-16);
    try { if (localStorage.getItem(SAVED_KEY) === mark) return; } catch (e) {}
    fetch(API + '/account/devices', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Authorization: 'Bearer ' + bearer },
      body: JSON.stringify({ platform: 'ios', token: deviceToken }),
    }).then(function (response) {
      if (response.ok) { try { localStorage.setItem(SAVED_KEY, mark); } catch (e) {} }
      else console.warn('sol-native: device not saved', response.status);
    }).catch(function (error) { console.warn('sol-native: device not saved', String(error)); });
  }

  push.addListener('registration', function (result) { saveDevice(result.value); });
  push.addListener('registrationError', function (error) {
    console.warn('sol-native: Apple gave no push token', JSON.stringify(error));
  });

  // Ask only after sign-in, so the prompt does not greet a new visitor.
  if (!memberToken()) return;
  push.checkPermissions().then(function (status) {
    if (status.receive === 'granted') return status;
    if (status.receive === 'denied') return status;
    return push.requestPermissions();
  }).then(function (status) {
    if (status && status.receive === 'granted') push.register();
  }).catch(function (error) { console.warn('sol-native: push setup failed', String(error)); });
})();
