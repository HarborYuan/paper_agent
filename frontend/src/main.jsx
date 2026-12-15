import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import './index.css'
import { initThemeSync, isEmbedMode } from './lib/base'
import App from './App.jsx'

initThemeSync()
document.documentElement.classList.toggle('pa-embed', isEmbedMode())

createRoot(document.getElementById('root')).render(
  <StrictMode>
    <App />
  </StrictMode>,
)
