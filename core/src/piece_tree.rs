//! Byte-addressed piece metadata. Backing storage and text boundaries are
//! deliberately handled by the document layer, not by this structure.

use std::collections::hash_map::RandomState;
use std::hash::BuildHasher;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Source {
    Original,
    Added,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Piece {
    pub source: Source,
    pub start: u64,
    pub len: u64,
}

type Link = Option<Box<Node>>;

struct Node {
    piece: Piece,
    priority: u64,
    bytes: u64,
    left: Link,
    right: Link,
}

fn size(node: &Link) -> u64 {
    node.as_ref().map_or(0, |n| n.bytes)
}

impl Node {
    fn new(piece: Piece, priority: u64, left: Link, right: Link) -> Box<Self> {
        let mut node = Box::new(Self {
            piece,
            priority,
            bytes: 0,
            left,
            right,
        });
        node.update();
        node
    }

    fn update(&mut self) {
        self.bytes = size(&self.left) + self.piece.len + size(&self.right);
    }
}

fn merge(left: Link, right: Link) -> Link {
    match (left, right) {
        (None, node) | (node, None) => node,
        (Some(mut a), Some(mut b)) => {
            if a.priority >= b.priority {
                a.right = merge(a.right.take(), Some(b));
                a.update();
                Some(a)
            } else {
                b.left = merge(Some(a), b.left.take());
                b.update();
                Some(b)
            }
        }
    }
}

fn priority(random: &RandomState, sequence: &mut u64) -> u64 {
    *sequence = sequence.wrapping_add(1);
    random.hash_one(*sequence)
}

// Fresh priorities prevent repeated splits of an original range from building
// a chain of equal-priority nodes. The backing data is never visited.
fn split(root: Link, offset: u64, random: &RandomState, sequence: &mut u64) -> (Link, Link) {
    let Some(mut node) = root else {
        return (None, None);
    };
    let left_len = size(&node.left);
    let end = left_len + node.piece.len;
    if offset < left_len {
        let (left, middle) = split(node.left.take(), offset, random, sequence);
        node.update();
        (left, merge(middle, Some(node)))
    } else if offset > end {
        let (middle, right) = split(node.right.take(), offset - end, random, sequence);
        node.update();
        (merge(Some(node), middle), right)
    } else if offset == left_len {
        let left = node.left.take();
        node.update();
        (left, Some(node))
    } else if offset == end {
        let right = node.right.take();
        node.update();
        (Some(node), right)
    } else {
        let left_piece = Piece {
            len: offset - left_len,
            ..node.piece
        };
        let right_piece = Piece {
            start: node.piece.start + left_piece.len,
            len: node.piece.len - left_piece.len,
            ..node.piece
        };
        let left = Some(Node::new(
            left_piece,
            priority(random, sequence),
            None,
            None,
        ));
        let right = Some(Node::new(
            right_piece,
            priority(random, sequence),
            None,
            None,
        ));
        (
            merge(node.left.take(), left),
            merge(right, node.right.take()),
        )
    }
}

/// A detached range, suitable for reinsertion by an undo transaction.
pub struct Fragment(Link);

impl Fragment {
    pub fn len(&self) -> u64 {
        size(&self.0)
    }

    pub fn is_empty(&self) -> bool {
        self.len() == 0
    }
}

/// An implicit randomized treap storing source ranges and subtree byte counts.
pub struct PieceTree {
    root: Link,
    random: RandomState,
    sequence: u64,
}

impl PieceTree {
    pub fn new(original_size: u64) -> Self {
        let mut tree = Self {
            root: None,
            random: RandomState::new(),
            sequence: 0,
        };
        if original_size != 0 {
            let priority = tree.next_priority();
            tree.root = Some(Node::new(
                Piece {
                    source: Source::Original,
                    start: 0,
                    len: original_size,
                },
                priority,
                None,
                None,
            ));
        }
        tree
    }

    fn next_priority(&mut self) -> u64 {
        priority(&self.random, &mut self.sequence)
    }

    pub fn len(&self) -> u64 {
        size(&self.root)
    }

    pub fn is_empty(&self) -> bool {
        self.len() == 0
    }

    /// Insert a range already written to the caller's append-only storage.
    /// On invalid range, leaves the tree unchanged.
    pub fn insert(&mut self, offset: u64, piece: Piece) -> Result<(), &'static str> {
        if offset > self.len() || piece.start.checked_add(piece.len).is_none() {
            return Err("invalid range");
        }
        if self.len().checked_add(piece.len).is_none() {
            return Err("document too large");
        }
        if piece.len == 0 {
            return Ok(());
        }
        let priority = self.next_priority();
        let (left, right) = split(self.root.take(), offset, &self.random, &mut self.sequence);
        let node = Some(Node::new(piece, priority, None, None));
        self.root = merge(merge(left, node), right);
        Ok(())
    }

    pub fn remove(&mut self, offset: u64, length: u64) -> Result<Fragment, &'static str> {
        let end = offset.checked_add(length).ok_or("invalid range")?;
        if end > self.len() {
            return Err("invalid range");
        }
        let (left, rest) = split(self.root.take(), offset, &self.random, &mut self.sequence);
        let (removed, right) = split(rest, length, &self.random, &mut self.sequence);
        self.root = merge(left, right);
        Ok(Fragment(removed))
    }

    /// Reinserts a detached fragment without copying its backing bytes.
    pub fn restore(&mut self, offset: u64, fragment: Fragment) -> Result<(), Fragment> {
        if offset > self.len() || self.len().checked_add(fragment.len()).is_none() {
            return Err(fragment);
        }
        let (left, right) = split(self.root.take(), offset, &self.random, &mut self.sequence);
        self.root = merge(merge(left, fragment.0), right);
        Ok(())
    }

    /// Visit only the pieces intersecting the requested byte range.
    pub fn visit(
        &self,
        offset: u64,
        length: u64,
        mut visitor: impl FnMut(Piece),
    ) -> Result<(), &'static str> {
        let end = offset.checked_add(length).ok_or("invalid range")?;
        if end > self.len() {
            return Err("invalid range");
        }
        fn walk(node: &Link, base: u64, start: u64, end: u64, visitor: &mut impl FnMut(Piece)) {
            let Some(node) = node else { return };
            let pos = base + size(&node.left);
            let piece_end = pos + node.piece.len;
            if start < pos {
                walk(&node.left, base, start, end, visitor);
            }
            let from = start.max(pos);
            let to = end.min(piece_end);
            if from < to {
                visitor(Piece {
                    source: node.piece.source,
                    start: node.piece.start + (from - pos),
                    len: to - from,
                });
            }
            if end > piece_end {
                walk(&node.right, piece_end, start, end, visitor);
            }
        }
        if length != 0 {
            walk(&self.root, 0, offset, end, &mut visitor);
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn validate(node: &Link) -> u64 {
        let Some(node) = node else { return 0 };
        for child in [&node.left, &node.right].into_iter().flatten() {
            assert!(node.priority >= child.priority);
        }
        let bytes = validate(&node.left) + node.piece.len + validate(&node.right);
        assert_eq!(node.bytes, bytes);
        bytes
    }

    fn materialize(tree: &PieceTree, original: &[u8], added: &[u8]) -> Vec<u8> {
        let mut result = Vec::new();
        tree.visit(0, tree.len(), |piece| {
            let source = match piece.source {
                Source::Original => original,
                Source::Added => added,
            };
            result.extend_from_slice(
                &source[piece.start as usize..(piece.start + piece.len) as usize],
            );
        })
        .unwrap();
        result
    }

    #[test]
    fn insert_remove_and_restore_preserve_source_ranges() {
        let original = b"abcdef";
        let added = b"XYZ";
        let mut tree = PieceTree::new(original.len() as u64);
        tree.insert(
            3,
            Piece {
                source: Source::Added,
                start: 0,
                len: 3,
            },
        )
        .unwrap();
        assert_eq!(materialize(&tree, original, added), b"abcXYZdef");
        let removed = tree.remove(2, 5).unwrap();
        assert_eq!(materialize(&tree, original, added), b"abef");
        assert_eq!(removed.len(), 5);
        assert!(tree.restore(2, removed).is_ok());
        assert_eq!(materialize(&tree, original, added), b"abcXYZdef");
        let mut parts = Vec::new();
        tree.visit(2, 5, |piece| parts.push(piece)).unwrap();
        assert_eq!(parts.iter().map(|piece| piece.len).sum::<u64>(), 5);
        assert!(tree.remove(u64::MAX, 1).is_err());
        assert_eq!(materialize(&tree, original, added), b"abcXYZdef");
    }

    #[test]
    fn random_edits_match_reference_bytes() {
        let original = b"abc\r\ndef\n";
        let mut expected = original.to_vec();
        let mut added = Vec::new();
        let mut tree = PieceTree::new(original.len() as u64);
        let mut rng = 17u64;
        for _ in 0..2000 {
            rng = rng.wrapping_mul(6364136223846793005).wrapping_add(1);
            let position = rng as usize % (expected.len() + 1);
            if rng & 1 == 0 || expected.is_empty() {
                let value = (rng >> 24) as u8;
                let start = added.len() as u64;
                added.push(value);
                expected.insert(position, value);
                tree.insert(
                    position as u64,
                    Piece {
                        source: Source::Added,
                        start,
                        len: 1,
                    },
                )
                .unwrap();
            } else {
                let len = ((rng >> 16) as usize % 8).min(expected.len() - position);
                let removed = tree.remove(position as u64, len as u64).unwrap();
                let saved = expected[position..position + len].to_vec();
                expected.drain(position..position + len);
                assert_eq!(materialize(&tree, original, &added), expected);
                if rng & 4 != 0 {
                    assert!(tree.restore(position as u64, removed).is_ok());
                    expected.splice(position..position, saved);
                }
            }
            assert_eq!(materialize(&tree, original, &added), expected);
            assert_eq!(validate(&tree.root), expected.len() as u64);
            let start = (rng >> 24) as usize % (expected.len() + 1);
            let count = ((rng >> 32) as usize % 16).min(expected.len() - start);
            let mut partial = Vec::new();
            tree.visit(start as u64, count as u64, |piece| {
                let source = match piece.source {
                    Source::Original => original.as_slice(),
                    Source::Added => added.as_slice(),
                };
                partial.extend_from_slice(
                    &source[piece.start as usize..(piece.start + piece.len) as usize],
                );
            })
            .unwrap();
            assert_eq!(partial, expected[start..start + count]);
        }
    }

    #[test]
    fn large_offsets_and_invalid_ranges_do_not_change_tree() {
        let mut tree = PieceTree::new(u64::MAX - 1);
        assert!(tree
            .insert(
                1,
                Piece {
                    source: Source::Added,
                    start: 0,
                    len: 2
                }
            )
            .is_err());
        assert_eq!(tree.len(), u64::MAX - 1);
        assert!(tree
            .insert(
                1,
                Piece {
                    source: Source::Added,
                    start: u64::MAX,
                    len: 1
                }
            )
            .is_err());
        let mut parts = Vec::new();
        tree.visit(u64::MAX - 3, 2, |piece| parts.push(piece))
            .unwrap();
        assert_eq!(
            parts,
            vec![Piece {
                source: Source::Original,
                start: u64::MAX - 3,
                len: 2
            }]
        );
        assert!(tree.visit(u64::MAX, 1, |_| {}).is_err());
    }
}
