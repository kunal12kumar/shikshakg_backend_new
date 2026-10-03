// Service worker for the push test page. It must sit at the root of the site it is served from.
// When the page is not in front, Firebase shows any message that carries a `notification` (ours do).
importScripts("https://www.gstatic.com/firebasejs/10.12.2/firebase-app-compat.js");
importScripts("https://www.gstatic.com/firebasejs/10.12.2/firebase-messaging-compat.js");

// The web app config is public by design (it identifies the project; it is not a secret).
firebase.initializeApp({
  apiKey: "AIzaSyDPK3vRFE5jVeWSGMQYxkyvvKHmKRTm91c",
  authDomain: "shikshakg-404ab.firebaseapp.com",
  projectId: "shikshakg-404ab",
  storageBucket: "shikshakg-404ab.firebasestorage.app",
  messagingSenderId: "664905422822",
  appId: "1:664905422822:web:4c886326181a6d93936827",
});

firebase.messaging();
