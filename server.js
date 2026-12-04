const path = require('path');
const express = require('express');
const PDFDocument = require('pdfkit');

const PORT = process.env.PORT || 3000;

// Claves de reCAPTCHA v2 (casilla "No soy un robot"), definidas en el archivo .env
const SITE_KEY = process.env.RECAPTCHA_SITE_KEY;
const SECRET_KEY = process.env.RECAPTCHA_SECRET_KEY;

if (!SITE_KEY || !SECRET_KEY) {
  throw new Error(
    'Faltan RECAPTCHA_SITE_KEY y/o RECAPTCHA_SECRET_KEY. ' +
      'En local: colócalas en .env. En Vercel: Settings → Environment Variables.'
  );
}

const app = express();
app.use(express.json({ limit: '10kb' }));
app.use(express.static(path.join(__dirname, 'public')));

// El frontend obtiene aquí la clave pública del captcha
app.get('/api/config', (req, res) => {
  res.json({ siteKey: SITE_KEY });
});

// Verifica el token del captcha contra Google (lado servidor)
async function verificarCaptcha(token) {
  const params = new URLSearchParams({ secret: SECRET_KEY, response: token });
  const resp = await fetch('https://www.google.com/recaptcha/api/siteverify', {
    method: 'POST',
    body: params,
  });
  const data = await resp.json();
  return data.success === true;
}

// Devuelve un Date (UTC) si el texto es una fecha válida AAAA-MM-DD, si no null
function parsearFecha(texto) {
  if (typeof texto !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(texto)) return null;
  const [a, m, d] = texto.split('-').map(Number);
  const fecha = new Date(Date.UTC(a, m - 1, d));
  if (fecha.getUTCFullYear() !== a || fecha.getUTCMonth() !== m - 1 || fecha.getUTCDate() !== d) {
    return null;
  }
  return fecha;
}

function formatearFecha(fecha) {
  return fecha.toLocaleDateString('es-ES', {
    day: 'numeric',
    month: 'long',
    year: 'numeric',
    timeZone: 'UTC',
  });
}

function nombreArchivo(nombre) {
  const slug = nombre
    .normalize('NFD')
    .replace(/[̀-ͯ]/g, '')
    .replace(/[^a-zA-Z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '')
    .toLowerCase()
    .slice(0, 50);
  return `datos-${slug || 'persona'}.pdf`;
}

app.post('/api/pdf', async (req, res) => {
  const { nombre, fechaNacimiento, token } = req.body || {};

  // 1. Validar datos
  const nombreLimpio = typeof nombre === 'string' ? nombre.trim() : '';
  if (!nombreLimpio || nombreLimpio.length > 100) {
    return res.status(400).json({ error: 'Ingresa un nombre válido (máximo 100 caracteres).' });
  }
  const fecha = parsearFecha(fechaNacimiento);
  if (!fecha || fecha > new Date() || fecha.getUTCFullYear() < 1900) {
    return res.status(400).json({ error: 'Ingresa una fecha de nacimiento válida.' });
  }

  // 2. Validar captcha: sin captcha resuelto no se genera ningún documento
  if (typeof token !== 'string' || !token) {
    return res.status(403).json({ error: 'Debes resolver el captcha para descargar el PDF.' });
  }
  let captchaOk = false;
  try {
    captchaOk = await verificarCaptcha(token);
  } catch (err) {
    console.error('Error verificando captcha:', err);
    return res.status(502).json({ error: 'No se pudo verificar el captcha. Intenta de nuevo.' });
  }
  if (!captchaOk) {
    return res.status(403).json({ error: 'Captcha inválido o expirado. Vuelve a resolverlo.' });
  }

  // 3. Generar el PDF
  const doc = new PDFDocument({
    size: 'A4',
    margin: 60,
    info: { Title: 'Datos personales', Author: 'Generador de PDF' },
  });

  res.setHeader('Content-Type', 'application/pdf');
  res.setHeader('Content-Disposition', `attachment; filename="${nombreArchivo(nombreLimpio)}"`);
  doc.pipe(res);

  doc.font('Helvetica-Bold').fontSize(24).fillColor('#1f2937').text('Datos personales', { align: 'center' });
  doc.moveDown(0.5);
  doc
    .moveTo(60, doc.y)
    .lineTo(doc.page.width - 60, doc.y)
    .strokeColor('#d1d5db')
    .stroke();
  doc.moveDown(2);

  doc.font('Helvetica').fontSize(11).fillColor('#6b7280').text('NOMBRE');
  doc.font('Helvetica-Bold').fontSize(16).fillColor('#111827').text(nombreLimpio);
  doc.moveDown(1.5);

  doc.font('Helvetica').fontSize(11).fillColor('#6b7280').text('FECHA DE NACIMIENTO');
  doc.font('Helvetica-Bold').fontSize(16).fillColor('#111827').text(formatearFecha(fecha));
  doc.moveDown(4);

  doc
    .font('Helvetica')
    .fontSize(9)
    .fillColor('#9ca3af')
    .text(`Documento generado el ${new Date().toLocaleString('es-ES')}`, { align: 'right' });

  doc.end();
});

// En local (npm start) se levanta el servidor; en Vercel se usa la app exportada
if (require.main === module) {
  app.listen(PORT, () => {
    console.log(`Servidor listo en http://localhost:${PORT}`);
  });
}

module.exports = app;
