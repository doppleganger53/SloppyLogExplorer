/* Shared MapLibre layer for sparse reception grids. Coordinates are local metres. */
(() => {
    const svgNS = "http://www.w3.org/2000/svg";
    const corners = [[0,0,0], [1,0,0], [1,-1,0], [0,-1,0],
                     [0,0,1], [1,0,1], [1,-1,1], [0,-1,1]];
    const faces = [[0,1,2,3], [4,7,6,5], [0,4,5,1], [1,5,6,2], [2,6,7,3], [3,7,4,0]];
    const shades = [0.78, 1, 0.86, 0.65, 0.72, 0.92];
    const mesh = new Float32Array(faces.flatMap(([a,b,c,d], face) =>
        [a,b,c,a,c,d].flatMap(index => [...corners[index], shades[face]])));
    const gridLines = new Float32Array(Array.from({length: 41}, (_, i) => {
        const at = i - 20;
        return [at,-20,0,1, at,20,0,1, -20,at,0,1, 20,at,0,1];
    }).flat());

    function components(color) {
        if (color.startsWith("#")) {
            const number = Number.parseInt(color.slice(1), 16);
            return [(number >> 16) & 255, (number >> 8) & 255, number & 255];
        }
        return color.match(/[\d.]+/g).slice(0, 3).map(Number);
    }

    function makeProgram(gl) {
        const vertex = `#version 300 es
            uniform mat4 matrix;
            uniform float edge;
            in vec4 corner;
            in vec3 position;
            in vec3 rgb;
            out vec3 color;
            void main() {
                gl_Position = matrix * vec4(position + corner.xyz * edge, 1.0);
                color = rgb * corner.w;
            }`;
        const fragment = `#version 300 es
            precision mediump float;
            uniform float opacity;
            in vec3 color;
            out vec4 result;
            void main() { result = vec4(color * opacity, opacity); }`;
        const program = gl.createProgram();
        const shaders = [];
        try {
            for (const [type, source] of [[gl.VERTEX_SHADER, vertex], [gl.FRAGMENT_SHADER, fragment]]) {
                const shader = gl.createShader(type);
                shaders.push(shader);
                gl.shaderSource(shader, source);
                gl.compileShader(shader);
                if (!gl.getShaderParameter(shader, gl.COMPILE_STATUS)) {
                    throw new Error(gl.getShaderInfoLog(shader));
                }
                gl.attachShader(program, shader);
            }
            gl.linkProgram(program);
            if (!gl.getProgramParameter(program, gl.LINK_STATUS)) {
                throw new Error(gl.getProgramInfoLog(program));
            }
            return program;
        } catch (error) {
            gl.deleteProgram(program);
            throw error;
        } finally {
            for (const shader of shaders) gl.deleteShader(shader);
        }
    }

    function localMatrix(matrix, origin, units) {
        const result = new Float32Array(16);
        for (let row = 0; row < 4; row += 1) {
            for (let column = 0; column < 3; column += 1) {
                result[column * 4 + row] = matrix[column * 4 + row] * units;
            }
            result[12 + row] = matrix[12 + row] + matrix[row] * origin.x + matrix[4 + row] * origin.y;
        }
        return result;
    }

    function transform(matrix, point) {
        return [0, 1, 2, 3].map(i =>
            matrix[i] * point[0] + matrix[4 + i] * point[1] + matrix[8 + i] * point[2] + matrix[12 + i]);
    }

    function pointerRay(matrix, x, y) {
        // Solve the two clip-space points as a single augmented system.
        const rows = [0, 1, 2, 3].map(i => [matrix[i], matrix[4+i], matrix[8+i], matrix[12+i],
                                               [x,y,-1,1][i], [x,y,1,1][i]]);
        for (let column = 0; column < 4; column += 1) {
            let pivot = column;
            for (let i = column + 1; i < 4; i += 1) {
                if (Math.abs(rows[i][column]) > Math.abs(rows[pivot][column])) pivot = i;
            }
            if (!rows[pivot][column]) return null;
            [rows[pivot], rows[column]] = [rows[column], rows[pivot]];
            const divisor = rows[column][column];
            rows[column] = rows[column].map(value => value / divisor);
            for (let i = 0; i < 4; i += 1) {
                if (i === column) continue;
                const factor = rows[i][column];
                rows[i] = rows[i].map((value, j) => value - factor * rows[column][j]);
            }
        }
        const start = rows.slice(0, 3).map(row => row[4] / rows[3][4]);
        const delta = rows.slice(0, 3).map((row, i) => row[5] / rows[3][5] - start[i]);
        return {start, delta};
    }

    function cubeIntersection(ray, x, y, z, size) {
        let near = 0;
        let far = 1;
        for (let axis = 0; axis < 3; axis += 1) {
            const low = axis === 0 ? x : axis === 1 ? y - size : z;
            const start = ray.start[axis];
            const delta = ray.delta[axis];
            if (delta === 0) {
                if (start < low || start > low + size) return Infinity;
                continue;
            }
            const first = (low - start) / delta;
            const second = (low + size - start) / delta;
            near = Math.max(near, Math.min(first, second));
            far = Math.min(far, Math.max(first, second));
            if (near > far) return Infinity;
        }
        return near;
    }

    function svgElement(name, attributes) {
        const node = document.createElementNS(svgNS, name);
        for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, value);
        return node;
    }

    class ReceptionCubeLayer {
        constructor(map, maplibre) {
            this.map = map;
            this.maplibre = maplibre;
            this.id = "reception-cubes";
            this.type = "custom";
            this.renderingMode = "3d";
            this.buffers = new Map();
            this.axes = svgElement("svg", {
                "aria-hidden": "true",
                style: "position:absolute;inset:0;width:100%;height:100%;pointer-events:none;z-index:1"
            });
            this.tooltip = document.createElement("div");
            this.tooltip.setAttribute("role", "status");
            this.tooltip.style.cssText = "position:absolute;pointer-events:none;z-index:5;max-width:300px;"
                + "background:#18212bee;color:white;padding:7px 9px;border-radius:5px;"
                + "font:12px/1.4 Arial,sans-serif;white-space:pre-line";
            this.tooltip.hidden = true;
            map.getContainer().append(this.axes, this.tooltip);
            map.on("mousemove", event => this.inspect(event.point));
            map.on("movestart", () => { this.tooltip.hidden = true; });
            map.on("mouseout", () => { this.tooltip.hidden = true; });
            map.on("click", event => {
                if (!this.frame?.onPick) return;
                const cube = this.pick(event.point);
                if (cube) this.frame.onPick(cube);
            });
        }

        setFrame(frame) {
            const old = this.frame;
            const size = frame.cellSize;
            if (!old || old.origin[0] !== frame.origin[0] || old.origin[1] !== frame.origin[1]) {
                this.origin = this.maplibre.MercatorCoordinate.fromLngLat(frame.origin);
                this.units = this.origin.meterInMercatorCoordinateUnits();
            }
            if (!old || old.colorKey !== frame.colorKey || old.cellSize !== size || old.offset !== frame.offset) {
                this.invalidateBuffers = true;
            }
            const sameLayers = old?.layers.length === frame.layers.length
                && old.layers.every((item, i) => item.cubes === frame.layers[i].cubes);
            this.frame = frame;
            if (!sameLayers || this.invalidateBuffers) {
                this.highest = 0;
                for (const {cubes} of frame.layers) {
                    for (const cube of cubes) this.highest = Math.max(this.highest, (cube[2] + 1) * size);
                }
                this.axisKey = null;
            }
            if (!this.map.getLayer(this.id)) this.map.addLayer(this);
            this.map.triggerRepaint();
        }

        clear() {
            this.frame = null;
            this.matrix = null;
            this.axisKey = null;
            this.axes.replaceChildren();
            this.tooltip.hidden = true;
            if (this.map.getLayer(this.id)) this.map.removeLayer(this.id);
        }

        onAdd(_map, gl) {
            try {
                this.error = null;
                this.program = makeProgram(gl);
                this.corner = gl.getAttribLocation(this.program, "corner");
                this.position = gl.getAttribLocation(this.program, "position");
                this.rgb = gl.getAttribLocation(this.program, "rgb");
                this.matrixUniform = gl.getUniformLocation(this.program, "matrix");
                this.edge = gl.getUniformLocation(this.program, "edge");
                this.opacity = gl.getUniformLocation(this.program, "opacity");
                this.mesh = gl.createBuffer();
                gl.bindBuffer(gl.ARRAY_BUFFER, this.mesh);
                gl.bufferData(gl.ARRAY_BUFFER, mesh, gl.STATIC_DRAW);
                this.grid = gl.createBuffer();
                gl.bindBuffer(gl.ARRAY_BUFFER, this.grid);
                gl.bufferData(gl.ARRAY_BUFFER, gridLines, gl.STATIC_DRAW);
                this.vao = gl.createVertexArray();
            } catch (error) {
                this.fail(error);
            }
        }

        onRemove(_map, gl) {
            for (const buffer of this.buffers.values()) gl.deleteBuffer(buffer);
            this.buffers.clear();
            gl.deleteVertexArray(this.vao);
            gl.deleteBuffer(this.mesh);
            gl.deleteBuffer(this.grid);
            gl.deleteProgram(this.program);
            this.program = null;
        }

        fail(error) {
            if (this.error) return;
            this.error = error.message || String(error);
            const message = this.error;
            setTimeout(() => { if (this.error === message) this.frame?.onError?.(message); }, 0);
        }

        bufferFor(gl, cubes) {
            if (this.buffers.has(cubes)) return this.buffers.get(cubes);
            const {cellSize, offset = -0.5, color} = this.frame;
            const vertices = new Float32Array(cubes.length * 6);
            cubes.forEach((cube, i) => {
                const [x,y,z,value] = cube;
                const index = i * 6;
                vertices[index] = (x + offset) * cellSize;
                vertices[index + 1] = -(y + offset) * cellSize;
                vertices[index + 2] = z * cellSize;
                const rgb = components(color(value));
                for (let channel = 0; channel < 3; channel += 1) vertices[index + 3 + channel] = rgb[channel] / 255;
            });
            const buffer = gl.createBuffer();
            gl.bindBuffer(gl.ARRAY_BUFFER, buffer);
            gl.bufferData(gl.ARRAY_BUFFER, vertices, gl.STATIC_DRAW);
            this.buffers.set(cubes, buffer);
            return buffer;
        }

        render(gl, args) {
            if (!this.frame || this.error || !this.program) return;
            const {layers, cellSize, offline} = this.frame;
            try {
                const matrix = args.defaultProjectionData?.mainMatrix || args.modelViewProjectionMatrix || args;
                // Use the world copy closest to the visible map after Antimeridian pans.
                const center = this.maplibre.MercatorCoordinate.fromLngLat(this.map.getCenter());
                const origin = {x: this.origin.x + Math.round(center.x - this.origin.x), y: this.origin.y};
                this.matrix = localMatrix(matrix, origin, this.units);
                const active = new Set(layers.map(layer => layer.cubes));
                for (const [cubes, buffer] of this.buffers) {
                    if (!this.invalidateBuffers && active.has(cubes)) continue;
                    gl.deleteBuffer(buffer);
                    this.buffers.delete(cubes);
                }
                this.invalidateBuffers = false;
                gl.useProgram(this.program);
                gl.bindVertexArray(this.vao);
                gl.uniformMatrix4fv(this.matrixUniform, false, this.matrix);
                gl.enable(gl.BLEND);
                gl.blendFunc(gl.ONE, gl.ONE_MINUS_SRC_ALPHA);
                gl.enable(gl.DEPTH_TEST);
                gl.depthFunc(gl.LEQUAL);
                gl.enableVertexAttribArray(this.corner);
                if (offline) {
                    const spacing = Math.max(25, cellSize * 5)
                        * Math.max(1, Math.ceil(2 ** (17 - this.map.getZoom())));
                    gl.depthMask(false);
                    gl.bindBuffer(gl.ARRAY_BUFFER, this.grid);
                    gl.vertexAttribPointer(this.corner, 4, gl.FLOAT, false, 16, 0);
                    gl.disableVertexAttribArray(this.position);
                    gl.disableVertexAttribArray(this.rgb);
                    gl.vertexAttrib3f(this.position, 0, 0, 0);
                    gl.vertexAttrib3f(this.rgb, 0.58, 0.64, 0.72);
                    gl.uniform1f(this.edge, spacing);
                    gl.uniform1f(this.opacity, 0.45);
                    gl.drawArrays(gl.LINES, 0, gridLines.length / 4);
                }
                gl.depthMask(true);
                gl.uniform1f(this.edge, cellSize);
                gl.enable(gl.CULL_FACE);
                gl.cullFace(gl.BACK);
                gl.frontFace(gl.CCW);
                gl.bindBuffer(gl.ARRAY_BUFFER, this.mesh);
                gl.vertexAttribPointer(this.corner, 4, gl.FLOAT, false, 16, 0);
                for (const {cubes, opacity} of layers) {
                    if (!cubes.length || opacity <= 0) continue;
                    gl.uniform1f(this.opacity, opacity);
                    gl.bindBuffer(gl.ARRAY_BUFFER, this.bufferFor(gl, cubes));
                    for (const [attribute, offset] of [[this.position, 0], [this.rgb, 12]]) {
                        gl.enableVertexAttribArray(attribute);
                        gl.vertexAttribPointer(attribute, 3, gl.FLOAT, false, 24, offset);
                        gl.vertexAttribDivisor(attribute, 1);
                    }
                    gl.drawArraysInstanced(gl.TRIANGLES, 0, mesh.length / 4, cubes.length);
                }
                gl.bindVertexArray(null);
                gl.disable(gl.CULL_FACE);
                this.drawAxes();
            } catch (error) {
                gl.bindVertexArray(null);
                gl.disable(gl.CULL_FACE);
                this.fail(error);
            }
        }

        drawAxes() {
            const width = this.axes.clientWidth;
            const height = this.axes.clientHeight;
            const {sourceLabel, cellSize} = this.frame;
            const key = [width, height, this.highest, sourceLabel, ...this.matrix].join(",");
            if (key === this.axisKey) return;
            this.axisKey = key;
            this.axes.replaceChildren();
            const project = point => {
                const [x,y,_z,w] = transform(this.matrix, point);
                return w > 0 ? [width * (1 + x/w) / 2, height * (1 - y/w) / 2] : null;
            };
            const line = (group, start, end, stroke, opacity, width = 1) => {
                const a = project(start);
                const b = project(end);
                if (a && b) group.append(svgElement("line", {
                    x1:a[0], y1:a[1], x2:b[0], y2:b[1], stroke, opacity, "stroke-width":width
                }));
            };
            const label = (point, text) => {
                const screen = project(point);
                if (!screen) return;
                const node = svgElement("text", {
                    x: Math.max(6, Math.min(width - 6, screen[0] + 4)),
                    y: Math.max(14, Math.min(height - 8, screen[1] - 5)),
                    fill: "white", stroke: "#141e29", "stroke-width": 3, "paint-order": "stroke",
                    "text-anchor": screen[0] > width - 150 ? "end" : "start",
                    style: "font:600 12px Arial,sans-serif"
                });
                node.textContent = text;
                this.axes.append(node);
            };
            const step = Math.max(25, cellSize * 5);
            const vertical = step * Math.max(1, Math.ceil(this.highest / step));
            const axes = [
                [[step,0,0], "East (m)", "#fca5a5"],
                [[0,-step,0], "North (m)", "#86efac"],
                [[0,0,vertical], "Height above surface (m, assumed)", "#93c5fd"]
            ];
            for (const [end, name, color] of axes) {
                line(this.axes, [0,0,0], end, "#141e29", 0.8, 4);
                line(this.axes, [0,0,0], end, color, 1, 2);
                label(end, name);
            }
            label([0,0,0], "0 m");
            if (sourceLabel) this.axes.setAttribute("data-height-source", sourceLabel);
        }

        pick(point) {
            if (!this.frame || !this.matrix) return null;
            const {layers, cellSize, offset = -0.5} = this.frame;
            const ray = pointerRay(this.matrix, point.x * 2 / this.axes.clientWidth - 1,
                1 - point.y * 2 / this.axes.clientHeight);
            if (!ray) return null;
            let best = null;
            let distance = Infinity;
            for (const {cubes, opacity} of layers) {
                if (opacity <= 0) continue;
                for (const cube of cubes) {
                    const hit = cubeIntersection(ray, (cube[0] + offset) * cellSize,
                        -(cube[1] + offset) * cellSize, cube[2] * cellSize, cellSize);
                    if (hit < distance) {
                        best = cube;
                        distance = hit;
                    }
                }
            }
            return best;
        }

        inspect(point) {
            if (!this.frame?.describe || this.map.isMoving()) return;
            const cube = this.pick(point);
            this.tooltip.hidden = !cube;
            if (!cube) return;
            this.tooltip.textContent = this.frame.describe(cube);
            const x = Math.max(4, Math.min(point.x + 12, this.axes.clientWidth - this.tooltip.offsetWidth - 4));
            const y = Math.max(4, Math.min(point.y + 12, this.axes.clientHeight - this.tooltip.offsetHeight - 4));
            this.tooltip.style.left = `${x}px`;
            this.tooltip.style.top = `${y}px`;
        }

        getState() {
            return {
                ready: Boolean(this.program && this.matrix && !this.error),
                cubeCount: this.frame?.layers.reduce((sum, layer) => sum + layer.cubes.length, 0) || 0,
                highest: this.highest || 0,
                error: this.error || null
            };
        }
    }

    window.ReceptionCubeLayer = ReceptionCubeLayer;
})();
