const destination = document.getElementById('oauth-continue');
if (destination instanceof HTMLFormElement) {
  destination.requestSubmit();
} else if (destination) {
  window.location.replace(destination.href);
}
