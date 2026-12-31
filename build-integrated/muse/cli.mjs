// For a trusted Node host on the same private VM. No shell, loopback server or command-line payloads.
import { execFile } from 'node:child_process'

export function vmCli(executable = 'omnikeep', args = [], options = {}) {
  return (entry, granted = false) => new Promise((resolve, reject) => {
    const command = [...args, 'space-call', ...(granted === true ? ['--grant'] : [])]
    const proc = execFile(executable, command, {
      ...options, encoding: 'utf8', shell: false, windowsHide: true, timeout: 120000, maxBuffer: 32 << 20,
    }, (error, stdout, stderr) => {
      try {
        if (error) {
          const code = JSON.parse(stderr.trim().split('\n').at(-1)).error
          reject(new Error(/^[a-z_]{1,64}$/.test(code) ? code : 'vm_error'))
        } else {
          resolve(JSON.parse(stdout))
        }
      } catch {
        reject(new Error('invalid_vm_reply'))
      }
    })
    proc.stdin.on('error', () => reject(new Error('vm_unavailable')))
    proc.stdin.end(JSON.stringify(entry))
  })
}
