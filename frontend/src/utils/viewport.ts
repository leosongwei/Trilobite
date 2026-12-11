// Pin the app height to the visual viewport.
//
// Two mobile problems come from letting the document own its height: browsers
// resolve 100vh against the *largest* viewport, so with the URL bar visible the
// layout is taller than the screen and the page scrolls -- which pushes the top
// bar (menu toggle) off screen and leaves the input below the fold. And the
// on-screen keyboard shrinks the visual viewport without always resizing the
// layout viewport, hiding the input behind it.
//
// So the app is a fixed-height column that scrolls internally (style.css), and
// --app-height follows visualViewport.height here. CSS keeps a
// 100vh/100dvh fallback for the pre-JS frame and for browsers without
// visualViewport.
export function startViewportSync(): void {
  const root = document.documentElement
  const vv = window.visualViewport
  if (!vv) return

  const apply = () => {
    // Pinch zoom shrinks visualViewport.height without giving the app less
    // room; leaving the layout at full height keeps zoomed content scrollable.
    if (vv.scale > 1.01) return
    root.style.setProperty('--app-height', `${Math.round(vv.height)}px`)
  }

  vv.addEventListener('resize', apply)
  vv.addEventListener('scroll', apply)
  apply()
}
