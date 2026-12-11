import { createApp } from 'vue'
import App from './App.vue'
import './style.css'
import './icons.css'
import { initHljsTheme } from './utils/hljsTheme'
import { startViewportSync } from './utils/viewport'

// highlight.js token colors follow the UI theme (file manager code view).
initHljsTheme()
// Keep the app height equal to the visual viewport (mobile URL bar, keyboard).
startViewportSync()

const app = createApp(App)
app.mount('#app')
