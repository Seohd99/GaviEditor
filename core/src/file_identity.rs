//! Stable file identity when the platform exposes one for an open handle.

use std::fs::File;
use std::io;

#[cfg(windows)]
pub(crate) fn identity(file: &File) -> io::Result<Option<(u64, u64)>> {
    use std::ffi::c_void;
    use std::os::windows::io::AsRawHandle;

    #[repr(C)]
    #[derive(Default)]
    struct FileTime {
        low: u32,
        high: u32,
    }
    #[repr(C)]
    #[derive(Default)]
    struct FileInformation {
        attributes: u32,
        creation: FileTime,
        access: FileTime,
        write: FileTime,
        volume: u32,
        size_high: u32,
        size_low: u32,
        links: u32,
        index_high: u32,
        index_low: u32,
    }
    #[link(name = "kernel32")]
    extern "system" {
        fn GetFileInformationByHandle(handle: *mut c_void, info: *mut FileInformation) -> i32;
    }

    let mut info = FileInformation::default();
    // The handle belongs to this live File and the output is a valid C-layout buffer.
    let success = unsafe { GetFileInformationByHandle(file.as_raw_handle(), &mut info) };
    if success == 0 {
        return Err(io::Error::last_os_error());
    }
    let index = (u64::from(info.index_high) << 32) | u64::from(info.index_low);
    Ok((index != 0).then_some((u64::from(info.volume), index)))
}

#[cfg(unix)]
pub(crate) fn identity(file: &File) -> io::Result<Option<(u64, u64)>> {
    use std::os::unix::fs::MetadataExt;
    let metadata = file.metadata()?;
    Ok(Some((metadata.dev(), metadata.ino())))
}

#[cfg(not(any(windows, unix)))]
pub(crate) fn identity(_file: &File) -> io::Result<Option<(u64, u64)>> {
    Ok(None)
}
