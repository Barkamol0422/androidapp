// Builds FRIDGEWISE.apk (debug-signed, installable). Needs Node 20+, JDK 21 and the Android SDK (Android Studio installs it).
const { execSync } = require('child_process'), fs = require('fs'), path = require('path'), os = require('os');
const run = (c, o = {}) => execSync(c, { stdio: 'inherit', ...o });
const win = process.platform === 'win32';

// The app needs www/config.js (Supabase URL + key) or every phone runs alone in offline demo mode
const cfg = path.join('www', 'config.js');
if (!fs.existsSync(cfg)) { console.error('Missing www/config.js — copy it next to www/index.html (see README). Without it phones cannot sync.'); process.exit(1); }
if (!/supabaseUrl:\s*'https:\/\/[^']+'/.test(fs.readFileSync(cfg, 'utf8'))) console.warn('\nWARNING: www/config.js has no supabaseUrl — the app will run in offline demo mode and phones will not sync.\n');

// Firebase (free) for alerts while the app is closed: put google-services.json next to this file
const gsRoot = 'google-services.json', gsApp = path.join('android', 'app', 'google-services.json');
const push = fs.existsSync(gsRoot) || fs.existsSync(gsApp);
fs.writeFileSync(path.join('www', 'build-info.js'), `// Written by build.js\nwindow.FW_BUILD = { push: ${push} };\n`);
if (!push) console.warn('\nNOTE: no google-services.json found — household alerts will only show while the app is open (README step 7).\n');

// Install dependencies if any are missing (e.g. the notifications plugin added in this version)
const deps = Object.keys(require('./package.json').dependencies || {});
if (deps.some(d => !fs.existsSync(path.join('node_modules', ...d.split('/'))))) run('npm install');
if (!fs.existsSync('android')) run('npx cap add android');
if (fs.existsSync(gsRoot)) fs.copyFileSync(gsRoot, gsApp);

// Allow plain-http traffic to the laptop and the camera
const mf = path.join('android', 'app', 'src', 'main', 'AndroidManifest.xml');
let m = fs.readFileSync(mf, 'utf8');
if (!/usesCleartextTraffic/.test(m)) m = m.replace(/<application(\s)/, '<application android:usesCleartextTraffic="true"$1');
// Camera (list photos + barcodes), network, and notifications: Android 13+ asks the user (POST_NOTIFICATIONS);
// exact alarms make reminders arrive on time; BOOT_COMPLETED restores them after a restart.
for (const p of ['CAMERA', 'ACCESS_NETWORK_STATE', 'POST_NOTIFICATIONS', 'SCHEDULE_EXACT_ALARM', 'RECEIVE_BOOT_COMPLETED', 'VIBRATE'])
  if (!m.includes('android.permission.' + p)) m = m.replace('</manifest>', `    <uses-permission android:name="android.permission.${p}" />\n</manifest>`);
if (!m.includes('android.hardware.camera')) m = m.replace('</manifest>', '    <uses-feature android:name="android.hardware.camera" android:required="false" />\n</manifest>');
// Push notifications shown by Android itself (app closed) use our icon, colour and channel
if (!m.includes('default_notification_icon'))
  m = m.replace('</application>', `    <meta-data android:name="com.google.firebase.messaging.default_notification_icon" android:resource="@drawable/ic_stat_fridgewise" />
        <meta-data android:name="com.google.firebase.messaging.default_notification_color" android:resource="@color/fw_notification" />
        <meta-data android:name="com.google.firebase.messaging.default_notification_channel_id" android:value="fw-shopping" />
    </application>`);
fs.writeFileSync(mf, m);
const colors = path.join('android', 'app', 'src', 'main', 'res', 'values', 'fw_colors.xml');
fs.mkdirSync(path.dirname(colors), { recursive: true });
fs.writeFileSync(colors, '<?xml version="1.0" encoding="utf-8"?>\n<resources>\n    <color name="fw_notification">#0C6A4E</color>\n</resources>\n');

// Small white status-bar icon for notifications (Android shows it as a silhouette)
const icon = path.join('android', 'app', 'src', 'main', 'res', 'drawable', 'ic_stat_fridgewise.xml');
if (!fs.existsSync(icon)) {
  fs.mkdirSync(path.dirname(icon), { recursive: true });
  fs.writeFileSync(icon, `<vector xmlns:android="http://schemas.android.com/apk/res/android" android:width="24dp" android:height="24dp" android:viewportWidth="24" android:viewportHeight="24">
  <path android:fillColor="#FFFFFFFF" android:fillType="evenOdd" android:pathData="M7,2h10a2,2 0,0 1,2 2v16a2,2 0,0 1,-2 2H7a2,2 0,0 1,-2 -2V4a2,2 0,0 1,2 -2zM7,4v6h10V4zM7,12v8h10v-8zM8.6,5.5h1.6v3H8.6zM8.6,13.5h1.6v4.5H8.6z"/>
</vector>
`);
}

// Find the Android SDK
const lp = path.join('android', 'local.properties');
if (!process.env.ANDROID_HOME && !process.env.ANDROID_SDK_ROOT && !fs.existsSync(lp)) {
  const sdk = [process.env.LOCALAPPDATA && path.join(process.env.LOCALAPPDATA, 'Android', 'Sdk'),
    path.join(os.homedir(), 'Library', 'Android', 'sdk'), path.join(os.homedir(), 'Android', 'Sdk')].filter(Boolean).find(p => fs.existsSync(p));
  if (!sdk) { console.error('Android SDK not found. Install Android Studio (it installs the SDK) or set ANDROID_HOME.'); process.exit(1); }
  fs.writeFileSync(lp, 'sdk.dir=' + sdk.replace(/\\/g, '/') + '\n');
}

run('npx cap sync android');
if (!win) try { fs.chmodSync(path.join('android', 'gradlew'), 0o755); } catch (e) {}
run(win ? 'gradlew.bat assembleDebug' : './gradlew assembleDebug', { cwd: 'android' });
fs.copyFileSync(path.join('android', 'app', 'build', 'outputs', 'apk', 'debug', 'app-debug.apk'), 'FRIDGEWISE.apk');
console.log('\nDone: FRIDGEWISE.apk');
