const params = new URLSearchParams(location.search);
const track = params.get('track');
// Telegram appends signed launch data to the fragment. The player needs none of it.
history.replaceState(null, '', location.pathname + location.search);

if (/^[1-9][0-9]{0,18}$/.test(track)) {
  const widget = new URL('https://w.soundcloud.com/player/');
  widget.searchParams.set('url', `https://api.soundcloud.com/tracks/${track}`);
  widget.searchParams.set('visual', 'true');
  widget.searchParams.set('auto_play', 'false');
  widget.searchParams.set('show_artwork', 'true');
  widget.searchParams.set('show_comments', 'false');
  widget.searchParams.set('download', 'false');

  const frame = document.createElement('iframe');
  frame.title = 'SoundCloud track';
  frame.allow = 'encrypted-media';
  frame.referrerPolicy = 'no-referrer';
  frame.src = widget.href;
  document.getElementById('player').replaceChildren(frame);
}
