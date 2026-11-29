// FRIDGEWISE settings. Put this file next to index.html (in the www folder).
// Supabase connection: without these two values the app runs in offline demo mode
// and phones can NOT see each other's data.
// The publishable key is meant to be public: the database rules (supabase/schema.sql) protect the data.
window.FW_CONFIG = {
  supabaseUrl: 'https://uzkusxysdwklvkawmslr.supabase.co',
  supabaseAnonKey: 'sb_publishable_8cxaYt2zNf3Kpv36MWFZag_rDUdGfrP',

  // Local AI server (server.py). Leave empty to set it in the app: Profile > AI server.
  aiUrl: '',
  aiToken: '',

  // Address the invite links point to (your GitHub Pages site).
  siteUrl: 'https://islomq.github.io/fridgewise/',

  // Purchase alerts server. Leave as is to use the free public ntfy.sh.
  ntfyUrl: 'https://ntfy.sh'
};
