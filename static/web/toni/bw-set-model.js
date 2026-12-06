(() => {
  'use strict';

  function renderer(canvas, steps) {
    const gl = canvas.getContext('webgl2', { antialias: true });
    if (!gl) throw new Error('This browser does not support the 3D viewer.');
    const program = gl.createProgram();
    const shaders = [
      [gl.VERTEX_SHADER, `#version 300 es
        in vec3 position;
        uniform vec3 center;
        uniform vec2 orbit;
        uniform vec3 scale;
        out vec3 viewPosition;
        void main() {
          vec3 p = position - center;
          float cy = cos(orbit.x), sy = sin(orbit.x);
          float cx = cos(orbit.y), sx = sin(orbit.y);
          p = vec3(cy * p.x + sy * p.z, p.y, -sy * p.x + cy * p.z);
          viewPosition = vec3(p.x, cx * p.y - sx * p.z, sx * p.y + cx * p.z);
          gl_Position = vec4(viewPosition * scale, 1.0);
        }`],
      [gl.FRAGMENT_SHADER, `#version 300 es
        precision highp float;
        in vec3 viewPosition;
        uniform vec3 material;
        out vec4 outputColor;
        void main() {
          vec3 normal = normalize(cross(dFdx(viewPosition), dFdy(viewPosition)));
          float light = 0.60 + 0.40 * max(0.0, dot(normal, normalize(vec3(-0.4, 0.7, 1.0))));
          outputColor = vec4(material * light, 1.0);
        }`]
    ];
    for (const [type, code] of shaders) {
      const shader = gl.createShader(type);
      gl.shaderSource(shader, code);
      gl.compileShader(shader);
      if (!gl.getShaderParameter(shader, gl.COMPILE_STATUS)) throw new Error('Could not start the 3D viewer.');
      gl.attachShader(program, shader);
      gl.deleteShader(shader);
    }
    gl.linkProgram(program);
    if (!gl.getProgramParameter(program, gl.LINK_STATUS)) throw new Error('Could not start the 3D viewer.');
    gl.useProgram(program);
    gl.enable(gl.DEPTH_TEST);
    const position = gl.getAttribLocation(program, 'position');
    const location = Object.fromEntries(['center', 'orbit', 'scale', 'material'].map(name => [name, gl.getUniformLocation(program, name)]));
    gl.enableVertexAttribArray(position);

    const min = [Infinity, Infinity, Infinity];
    const max = [-Infinity, -Infinity, -Infinity];
    const batches = steps.map(step => step.groups.map(({ vertices, rgb }) => {
      for (let i = 0; i < vertices.length; i++) {
        const axis = i % 3;
        min[axis] = Math.min(min[axis], vertices[i]);
        max[axis] = Math.max(max[axis], vertices[i]);
      }
      const buffer = gl.createBuffer();
      gl.bindBuffer(gl.ARRAY_BUFFER, buffer);
      gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(vertices), gl.STATIC_DRAW);
      return { buffer, length: vertices.length / 3, rgb };
    }));
    const center = min.map((value, axis) => (value + max[axis]) / 2);
    const radius = Math.max(0.01, Math.hypot(...max.map((value, axis) => value - center[axis])));
    return (yaw, pitch, zoom, step) => {
      const ratio = Math.min(devicePixelRatio || 1, 2);
      const width = Math.max(1, Math.round(canvas.clientWidth * ratio));
      const height = Math.max(1, Math.round(canvas.clientHeight * ratio));
      if (canvas.width !== width) canvas.width = width;
      if (canvas.height !== height) canvas.height = height;
      gl.viewport(0, 0, width, height);
      gl.clear(gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT);
      const size = 0.85 * zoom / radius;
      gl.uniform3fv(location.center, center);
      gl.uniform2f(location.orbit, yaw, pitch);
      gl.uniform3f(location.scale, size * Math.min(1, height / width), size * Math.min(1, width / height), -0.85 / radius);
      for (const [index, groups] of batches.entries()) {
        if (step !== null && index > step) break;
        for (const { buffer, length, rgb } of groups) {
          gl.bindBuffer(gl.ARRAY_BUFFER, buffer);
          gl.vertexAttribPointer(position, 3, gl.FLOAT, false, 0, 0);
          gl.uniform3fv(location.material, step !== null && index < step ? rgb.map(channel => 0.68 * channel + 0.21) : rgb);
          gl.drawArrays(gl.TRIANGLES, 0, length);
        }
      }
    };
  }

  const dialog = document.querySelector('[data-set-model]');
  if (!dialog) return;
  const canvas = dialog.querySelector('canvas');
  const status = dialog.querySelector('[data-model-status]');
  const view = dialog.querySelector('[data-model-view]');
  const parts = dialog.querySelector('[data-model-parts]');
  const controls = dialog.querySelector('[data-model-controls]');
  const prev = dialog.querySelector('[data-model-prev]');
  const next = dialog.querySelector('[data-model-next]');
  const all = dialog.querySelector('[data-model-all]');
  const progressKey = 'brickwork:build-step:' + dialog.dataset.setModel;
  let draw, model, loading, pointer;
  let yaw = 0.65, pitch = -0.35, zoom = 1, step = null;

  function redraw() {
    if (draw && dialog.open) draw(yaw, pitch, zoom, step);
  }

  function showStep(number) {
    const last = model.steps.length - 1;
    step = number === null ? null : Math.max(0, Math.min(last, number));
    status.textContent = (step === null ? 'Full model' : 'Step ' + (step + 1) + ' of ' + (last + 1))
      + (model.partial ? ' · Some model references could not be loaded.' : '');
    prev.disabled = step === null || step === 0;
    next.disabled = step === last;
    next.textContent = step === null ? 'Start building' : 'Next step';
    all.disabled = step === null;
    const list = step === null ? [] : model.steps[step].parts.map(part => {
      const li = document.createElement('li');
      li.textContent = part.count + ' × ' + part.color + ' · ' + part.name;
      return li;
    });
    parts.replaceChildren(...list);
    parts.hidden = step === null;
    try {
      if (step === null) localStorage.removeItem(progressKey);
      else localStorage.setItem(progressKey, step);
    } catch {
      // The viewer still works if this browser blocks storage.
    }
    redraw();
  }

  document.querySelector('[data-set-model-open]').addEventListener('click', async () => {
    dialog.showModal();
    if (draw) {
      redraw();
      return;
    }
    if (loading) return;
    loading = true;
    status.textContent = 'Loading model…';
    try {
      const response = await fetch(dialog.dataset.setModel);
      const result = await response.json();
      if (!response.ok) throw new Error(result.error || 'Could not load this model.');
      draw = renderer(canvas, result.steps);
      model = result;
      view.hidden = false;
      controls.hidden = model.steps.length < 2;
      const credits = dialog.querySelector('[data-model-credits]');
      credits.textContent = ['Geometry by LDraw.org and model authors', ...model.credits].join(' · ');
      credits.hidden = false;
      let saved = null;
      try {
        const stored = localStorage.getItem(progressKey);
        if (stored !== null && /^\d+$/.test(stored)) saved = Number(stored);
      } catch {
        // Progress is optional.
      }
      showStep(saved);
    } catch (error) {
      status.textContent = error instanceof SyntaxError ? 'Could not load this model.' : error.message;
    } finally {
      loading = false;
    }
  });
  prev.onclick = () => showStep(step - 1);
  next.onclick = () => showStep(step === null ? 0 : step + 1);
  all.onclick = () => showStep(null);
  const camera = {
    left: () => { yaw -= 0.2; },
    right: () => { yaw += 0.2; },
    in: () => { zoom = Math.min(3, zoom * 1.2); },
    out: () => { zoom = Math.max(0.5, zoom / 1.2); },
    reset: () => { yaw = 0.65; pitch = -0.35; zoom = 1; }
  };
  dialog.querySelectorAll('[data-camera]').forEach(button => button.onclick = () => {
    camera[button.dataset.camera]();
    redraw();
  });
  canvas.onpointerdown = event => {
    pointer = { id: event.pointerId, x: event.clientX, y: event.clientY };
    canvas.setPointerCapture(event.pointerId);
  };
  canvas.onpointermove = event => {
    if (pointer?.id !== event.pointerId) return;
    yaw += (event.clientX - pointer.x) * 0.012;
    pitch = Math.max(-Math.PI / 2, Math.min(Math.PI / 2, pitch + (event.clientY - pointer.y) * 0.012));
    pointer = { id: event.pointerId, x: event.clientX, y: event.clientY };
    redraw();
  };
  canvas.onlostpointercapture = () => { pointer = null; };
  new ResizeObserver(redraw).observe(canvas);
})();
