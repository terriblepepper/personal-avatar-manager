import formats from '../../../avatar/files/formats.json'
import { splitFilename } from './format'

const uploads = new Map(formats.map(format => [format.suffix, format]))
const generatedText = new Set(['.markdown','.yaml','.yml','.toml','.ini','.py','.js','.ts','.css','.xml','.sh','.sql','.svg'])
export const UPLOAD_ACCEPT = formats.map(format => format.suffix).join(',')
export const SOUL_ACCEPT = formats.filter(format => format.soul).map(format => format.suffix).join(',')

export function fileFormat(filename: string) {
  return uploads.get(splitFilename(filename).suffix.toLowerCase())
}

export function supportsSoulAsset(filename: string) {
  return !!fileFormat(filename)?.soul
}

export function previewKind(filename: string) {
  const suffix = splitFilename(filename).suffix.toLowerCase()
  return uploads.get(suffix)?.preview || (generatedText.has(suffix) ? 'text' : '')
}
