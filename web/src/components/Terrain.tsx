import { useEffect, useRef } from 'react'

// Draw a static point cloud once per size. No animation loop or GPU required.
export function Terrain({ className }: { className: string }) {
  const canvas = useRef<HTMLCanvasElement>(null)
  useEffect(() => {
    const el = canvas.current!
    const observer = new ResizeObserver(() => {
      const ctx = el.getContext('2d')
      if (!ctx) return
      const { width, height } = el.getBoundingClientRect()
      const scale = Math.min(devicePixelRatio, 2)
      el.width = width * scale
      el.height = height * scale
      ctx.scale(scale, scale)
      const rows = Math.min(110, Math.round(height / 3))
      const cols = Math.round(width / 3.6)
      const hills = (x: number, z: number) => {
        const ridge = Math.sin(x * 12 + z * 4.4) * 0.48 + Math.sin(x * 23 - z * 5.1) * 0.24
          + Math.cos(x * 39 + z * 4) * 0.12 + Math.sin(x * 79 - z * 7) * 0.045
        return (0.4 + ridge) * (1 - z * z) * (0.6 + 1.5 * Math.abs(x))
      }
      const amplitude = Math.min(width * .17, height * .245)
      const horizon = new Float32Array(cols + 1).fill(height)
      for (let r = rows; r >= 0; r--) {
        const z = r / rows
        for (let i = 0; i <= cols; i++) {
          const x = i / cols - .5
          const h = hills(x * (1.25 - .45 * z) - .09, z)
          const y = height * (.46 + z * .53) - h * amplitude
          if (y > horizon[i]) continue
          horizon[i] = y
          const opacity = (.12 + .58 * Math.max(h, 0)) * (1 - z ** 2)
          const radius = Math.min(2, 1.05 + z + h * .4)
          ctx.fillStyle = `rgba(181, 250, 88, ${opacity})`
          ctx.fillRect(i * width / cols, y, radius, radius)
        }
      }
    })
    observer.observe(el)
    return () => observer.disconnect()
  }, [])
  return <canvas ref={canvas} aria-hidden="true" className={className} />
}
