(function () {
  'use strict';

  const HEADSHOT_DIRECTORY = 'CE_Team_Headshots_Named/';
  const headshots = {
    'alex huang': 'Alex_Huang_Slide_46.png',
    'alexx huang': 'Alex_Huang_Slide_46.png',
    'angus cheng': 'Angus_Cheng_Slide_46.png',
    'ariel fan': 'Ariel_Fan_Slide_46.png',
    'arielx fan': 'Ariel_Fan_Slide_46.png',
    'ben lai': 'Ben_Lai_Slide_46.png',
    'bingyue': 'Bingyue_Slide_45.png',
    'bingyue sun': 'Bingyue_Slide_45.png',
    'brenton': 'Brenton_Slide_44.png',
    'brenton wu': 'Brenton_Slide_44.png',
    'charles chu': 'Charles_Chu_Slide_44.png',
    'dean chen': 'Dean_Chen_Slide_46.png',
    'ernie wu': 'Ernie_Wu_Slide_46.png',
    'frank lee': 'Frank_Lee_Slide_44.png',
    'frank yang': 'Frank_Yang_Slide_44.png',
    'hannah hung': 'Hannah_Hung_Slide_46.png',
    'henry su': 'Henry_Su_Slide_44.png',
    'henryx su': 'Henry_Su_Slide_44.png',
    'jack lee': 'Jack_Lee_Slide_44.png',
    'jackx lee': 'Jack_Lee_Slide_44.png',
    'jonathan': 'jonathan.jpg',
    'jonathan tsao': 'jonathan.jpg',
    'kevin chuang': 'Kevin_Chuang_Slide_46.png',
    'kj': 'KJ_Slide_44.png',
    'kj fang': 'KJ_Slide_44.png',
    'lydia chien': 'Lydia_Chien_Slide_44.png',
    'lydiax chien': 'Lydia_Chien_Slide_44.png',
    'margo lai': 'Margo_Lai_Slide_46.png',
    'matt chen': 'Matt_Chen_Slide_45.png',
    'minjie wang': 'Minjie_Wang_Slide_46.png',
    'robin shen': 'Robin_Shen_Slide_46.png',
    'sam': 'Sam 1.jpg',
    'sam hsu': 'Sam 1.jpg',
    'steven': 'Steven_Chen_Slide_45.png',
    'steven chen': 'Steven_Chen_Slide_45.png',
    'steven1 chen': 'Steven_Chen_Slide_45.png',
    'steve wu': 'Steve_Wu_Slide_46.png',
    'timdaway': 'Timdaway_Slide_44.png',
    'timdaway lai': 'Timdaway_Slide_44.png',
    'tony yeh': 'Tony_Yeh_Slide_46.png',
    'wesley': 'Wesley_Kuo_Slide_45.png',
    'wesley kuo': 'Wesley_Kuo_Slide_45.png',
    'yu-wei': 'Yu-Wei_Chen_Slide_45.png',
    'yu-wei chen': 'Yu-Wei_Chen_Slide_45.png',
    'zhiqiang cai': 'Zhiqiang_Cai_Slide_44.png',
    'zou juan': 'Zou_Juan_Slide_45.png',
    'juan zou': 'Zou_Juan_Slide_45.png',
  };

  function normalizeName(value) {
    return String(value ?? '')
      .trim()
      .toLowerCase()
      .replace(/\s+/g, ' ')
      .replace(/[’]/g, "'");
  }

  function escapeHtml(value) {
    return String(value ?? '').replace(/[&<>"']/g, char => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
    })[char]);
  }

  window.engineerHeadshotUrl = function (name, { highResolution = false } = {}) {
    const filename = headshots[normalizeName(name)];
    if (!filename) return '';
    return highResolution
      ? `${HEADSHOT_DIRECTORY}2k/${filename.replace(/\.[^.]+$/, '.webp')}`
      : `${HEADSHOT_DIRECTORY}${filename}`;
  };

  window.engineerIdentityHtml = function (name) {
    const displayName = String(name ?? '');
    const imageUrl = window.engineerHeadshotUrl(displayName);
    const image = imageUrl
      ? `<img class="engineer-headshot" src="${escapeHtml(imageUrl)}" alt="" loading="lazy" onerror="this.hidden=true">`
      : '';
    return `<span class="engineer-identity">${image}<span class="engineer-name">${escapeHtml(displayName)}</span></span>`;
  };
}());
