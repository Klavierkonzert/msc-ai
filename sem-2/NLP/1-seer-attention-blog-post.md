# Seer Attention: Trainable Sparse Attention


# Introduction

This section introduces modern approaches to **Exact Attention** used in LLMs from very basics. A prepared reader is may freely skip this section, however it can be useful to consult as the introduced notations will be used across the whole post.
## Attention

Given an input prompt sequence of length $t_0$, **LLM inference** in decoders tracks two phases:

0. **Prefilling** - the phase right before generating the first output token, which constructs KV cache out of prompt tokens, employing casual **masked self-attention**. Prompt tokens are mapped to the key, query and value projections (stacked into matrices $\mathbf{Q}_0, \mathbf{K}_0, \mathbf{V}_0 \in \mathbb{R}^{t_0 \times d}$). Since the whole sequence is already known, attention is calculated **in parallel** as the whole bulk. $K_0$ and $V_0$ are then kept in GPU memory (HBM) so that they don't have to be recomputed again, while query matrix $\mathbf{Q}_0$ is discarded. _In encoder-decoder architectures this step also includes *cross-attention*_. Finally, the last token is fed to the model's head to sample the first token. The next tokens's key and value representations are appended to $\mathbf{K}_0, \mathbf{V}_0$.

1. **Decoding**: a newly output token $\tau_t$ attends to keys and values $\mathbf{K}_t, \mathbf{V}_t$ of the processed sequence so far (**_prefix_**), indexed from $-t_0$ to $t$, and the next token $\tau_{t+1}$ is sampled. The autoregressive nature of this phase is exactly what makes it difficult to parallelize, in contrast to other attention layers, and one cannot simply calculate attention for the whole sequence. 

For the given sequence, composed of prompt tokens (whose $K,V$ projections are cached) and appended newly generated output tokens, attention is calculated as follows:

$$\displaystyle Attn(t) = \text{softmax}\left(\mathbf{Q K^T}{\sqrt{d^{-1}}}\right)\mathbf{V} \in \mathbb{R}^{t \times d}\tag{0}$$

In decoding phase these autoregressively filled matrices $\mathbf{Q}\equiv\mathbf{Q}_{t}\in \mathbb{R}^{t \times d};\ \mathbf{K}\equiv\mathbf{K}_{t},\ \mathbf{V}\equiv\mathbf{V}_{t}\in \mathbb{R}^{(t+t_0) \times d}$ are query-, key- and value-projection vectors (packed into matrices rowwise) respectively assembled at timestep $t$ of the decoding process, and $t_0$ is the length of the prompt sequence, $d$ - dimension of projections.

In modern _long reasoning_, LLMs predominantly drop explicit cross-attention layers in favour of concatenating everything into one long prompt, which cached attention keys and values' vectors are kept in HBM and read with a significant latency as opposed to on-chip memory (SRM). That's why accelerating GPU's access to self-attention values is crucial.

## Autoregressive KV Cache

Natural fix to this problem is to cache intermediate results, reused at every step when a newly generated token queries cached values, during decoding phase.

Let $\mathbf{a}_t=\text{softmax}\left(\mathbf{q}_t \mathbf{K}_{t}^\mathbf{T} {\sqrt{d^{-1}}}\right)\mathbf{V}_{t} \in \mathbb{R}^{1\times d}$ - attention computed for the newly generated token $\tau_t$ at timestep $t$, and $\mathbf{q}_t,\ \mathbf{k}_t,\ \mathbf{v}_t$ - its query, key and value projections of $\tau_t$. One can clearly decompose masked self-attention as follows:

$$Attn(t) = \text{softmax}\left(\mathbf{Q}_{t} \mathbf{K^T}_{t} {\sqrt{d^{-1}}}\right)\mathbf{V}_{t} = \begin{bmatrix}
    Attn(t-1)\\
    \mathbf{a}_t
\end{bmatrix} 
\tag{1}$$


<a id="last-row-attention"></a>

In its turn, the last row is decomposed as

$$\mathbf{a}_t \equiv
    \text{softmax}\left(\mathbf{q}_t  \begin{bmatrix} \mathbf{K}_{t-1}^\mathbf{T},\ \mathbf{k}_t^\mathbf{T} \end{bmatrix} {\sqrt{d^{-1}}}\right)
    \begin{bmatrix}
    \mathbf{V}_{t-1} \\
    \mathbf{v}_t
\end{bmatrix}
\tag{2}
$$

_For simplification, $\sqrt{d^{-1}}$ is dropped in exponents in all the derivations below._

Since attention of the previous $i<t$ tokens does not change, it suffices to calculate only this attention vector at each step, while appending key- and value-projections of the last token to KV cache $(K_t, V_t)$. This fact will be widely used in the further derivations. As the result, the whole computation complexity decreases from $\mathcal{O}(N^2)$ to $\mathcal{O}(N)$, where $N$ is final sequence length - however, at the cost of keeping accumulated cache in HBM. As soon as the prefix value is small this is not a problem, but for large token contexts it becomes a dominant constraint both in terms of size and access speed to the memory.



## Arithmetic intensity & Memory Cost of Keeping KV Cache
<!-- or Arithmetic Intensity of Loading GPU and HBM -->

$$\alpha=\frac{\text{FLOPS}}{\text{bytes}} \tag{3}$$
## Optimization of KV Cache Structure
### GQA

**Grouped query attention** ([Ainslie et al., 2023](https://arxiv.org/abs/2305.13245)) divides query heads into $G$ groups, each of which shares a single key head and value head, thus substantially decreasing memory requirements associated with KV cache during decoding while preserving near-optimal quality.

Given $H$ query heads, the number of key-value heads is defined as $G=H/g$, where $g$ - number of query heads in each group corresponding to one key-value pair. If $g=1$, GQA turns into MHA. The larger the group size, the less memory it's necessary to allocate for KV cache - however, at the cost of decreased quality of attention approximation. Since larger models relatively less suffer from memory bandwidth overhead while scaling $H$ as model size increases, GQA scales arithmetic intensity of attention as 

<!-- check this expression and elaborate derivation & importance for scaling models -->
$$\alpha = \frac{d^2H+Hd}{H/g} \approx g$$

<!-- center caption + mb elaborate a bit -->
<img src="https://arxiv.org/html/2305.13245v3/images/gmq_architecture.png">
<p align="center">Grouped query attention scheme illustrated for $g=2$ and $H=8$.</p>



### Paged Attention

...


## Flash Attention
This attention implementation, introduced in [Dao et al. (2022)](https://arxiv.org/abs/2205.14135), provides further optimization by making attention algorithm IO-aware by accounting read-write overhead between different GPU memory layers (SRAM, HBM).

The core idea - to **tile the matrices**, keep intermediate values in fast on-chip memory (SRAM, registers) and compute attention block by block, while **accumulating softmax** statistics gradually. This moves overhead from attention computations to KV cache access.

### Online SoftMax
For masked self-attention, given timestep $t$, the last $t$-token queries keys and aggregates values as follows:
$$\displaystyle\text{softmax}\left(\mathbf{q}_t  \mathbf{K}_{t}^{\mathbf T}\right) 
= \frac{\operatorname{\mathbf{exp}}(\mathbf{q}_t  \mathbf{K}_t^\mathbf{T})}{\displaystyle\sum_{j=-t_0}^t \exp(\mathbf{q}_t  \mathbf{k}_{j}^\mathbf{T})} 
\equiv \frac{\operatorname{\mathbf{exp}}(\mathbf{q}_t \mathbf{K}_t^\mathbf{T} - m_t \ \mathbf{1}_{1\times t})}{\underbrace{\sum_{j=-t_0}^t \exp(\mathbf{q}_t  \mathbf{k}_j^\mathbf{T} - m_t)}_{l_t}} \equiv $$
$$
\equiv \frac{\operatorname{\mathbf{exp}}(\mathbf{q}_t  \mathbf{K}_t^\mathbf{T} - m_t \ \mathbf{1}_{1\times t})}{l_{t-1} \underbrace{\exp(m_{t-1}-m_t)}_{\text{rescaling the sum}} + \exp(\mathbf{q}_t \mathbf{k}_t^\mathbf{T} - m_t)} \in \mathbb{R}^{1\times t} \tag{4}
$$

where here and below bold $\operatorname{\mathbf{exp}}: \mathbb{R}^t \rarr \mathbb{R}^t$ exponentiates each input vector's entry independently; $m_t$ is a recursively updated maximum attention score, introduced for numerical stability (to prevent overflow):
$$m_t := \max(m_{t-1}, \mathbf{q}_t  \mathbf{k}_t^\mathbf{T}),\ m_0:=-\infty$$ 

and $l_t$ is a recursively updated sum of exponents, $l_0:=0$. Both statistics are scalar numbers, which can be updated in parallel. This algorithm reduces computation cost from $\mathcal{O}(N^2)$ to $\mathcal{O}(N)$ _wrt. sequence length_ while leaving space complexity unchanged.

Hence the idea behind the algorithm, presented in [Milakow and Gimelshein (2018)](https://arxiv.org/abs/1805.02867), is to store running maximum score and sum of exponents, while updating when necessary.

### _Lazy_ Attention
Introduced in [Rabe and Staats (2022)](https://arxiv.org/abs/2112.05682), this implementation modifies attention calculation by recursively updating the attention sum, while moving division by normalization term $\exp(m_i)$ to the very end of the computation. 

Applying this idea to the online softmax formula [above](#online-softmax), one obtains an expression for _lazy_ self-attention for the last token:

$$\displaystyle \mathbf{a}_t = \frac{\overbrace{\displaystyle\sum_{j=-t_0}^{t} \exp(\mathbf{q}_i \mathbf{k}_{j}^\mathbf{T}) \mathbf{v}_j}^{\text{running sum } \mathbf s_t}}{\underbrace{\displaystyle\sum_{j''=-t_0}^t \exp(\mathbf{q}_t \mathbf{k}_{j''}^\mathbf{T})}_{l'_t \text{ (not normalized } l_t\text{)}}} \equiv \frac{\mathbf{s}_{t-1}\overbrace{\exp(m_{t-1}-m_t)}^{\text{rescaling old } \mathbf{s}} + \mathbf{v}_t \exp(\mathbf{q}_t\mathbf{k}_t^\mathbf{T} - m_t)}
{l'_{t-1} + \exp(\mathbf{q}_t \mathbf{k}_t^\mathbf{T} - m_t)} \tag{5}$$

Where the sum in the numerator $\mathbf{s}_t \in \mathbb{R}^d,\ \mathbf{s}_0:=\mathbf{0}$ is calculated recursively, and $l'_t,\ m_t$ are calculated in the similar manner as above.

By storing attention sum $\mathbf{s}_t$ in on-chip memory, this attention algorithm never fully materialises the matrices, requiring only $\mathcal{O}(\log N)$ memory _wrt. sequence length_ to store an additional index into the list of queries, as opposed to $\mathcal{O}(N^2)$ of standard calculation. Since all the intermediate attention matrix $\mathbf{s}_{(\cdot)}$ parts are forgotten at the course of summation, authors apply checkpointing of the gradients to the summing function to furher reuse them in the backpropagation pass.

In modern **attention kernels**, e.g. in **Flash attention** family, the operations of updating $l_t$, $m_t$ and $\mathbf{s}_t$ are fused with matrix multiplications inside kernels to fully utilize GPU gates.

### Blocked Attention
Each output row of attention only needs a corresponding row of $Q$ matrix and all $K, V$  (see [**Eq. (2)**](#last-row-attention)), thus one could split these matrices into blocks and iterate over blocks: load one $Q$ block and one $K/V$ block into SRAM, compute intermediate scores, accumulate the output partially and repeat.

0) During **prefilling** phase, $\mathbf{Q}$ is split into $\lceil t_0/B\rceil$ blocks and $\mathbf{K}, \mathbf{V}$ are split into $\lceil t_0/B_{KV}\rceil$ along sequence dimension (rowwise) to fit to SRAM. 
1) In **decoding** phase $Q$ may be split into blocks of size $1$, of size equal to the number of generated tokens (**chunked decoding** or **speculative decoding**) or number of stacked tokens $g$ of Q-group in case of [**GQA**](#gqa).

Then inside two nested loops - over blocks of $K,V$ and $Q$ the attention, calculated for the blocks $\mathbf{Q}_i$ and $\mathbf{K}_j,\mathbf{V}_j$ at each step $i,j$ with indexing over blocks and dropped normalisation term, looks like this:

$$\mathbf{A}_{ij}= \displaystyle\sum_{j'=1}^j \left[\exp(\mathbf{Q}_i \mathbf{K}_{j'}^\mathbf{T} - \mathbf{m}_{ij}) \overbrace{\operatorname{diag}^{-1}}^{\text{division}}(\underbrace{\sum_{j''=1}^{j} \operatorname{rowsum}\exp(\mathbf{Q}_i \mathbf{K}_{j''}^\mathbf{T} - \mathbf{m}_{ij})}_{\mathbf{l}_{ij}}) \  \mathbf{V}_{j'}\right]$$

This sum over $j'=1...j$ is **computed recursively** by rescaling old computations and summing up each new contribution as follows:
$$\mathbf{A}_{ij} = \operatorname{diag}^{-1}(..) \left[\operatorname{diag}(..)\operatorname{\mathbf{exp}}(..) \mathbf{A}_{i,j-1} + \underbrace{\operatorname{\mathbf{exp}}(..) \operatorname{\mathbf{exp}}(...) \mathbf{V}_j}_{\text{new contribution}} \right] $$

The algorithm is precisely described and illustrated [in this blog](https://astralord.github.io/posts/transformer-inference-optimization-toolset/#flashattention).

## RoPE
# Sparse Attention
## Quest
### Attention Sinks
## Seer Attention
### 1.

# Further Optimizations
Speculative decoding, ...

# References & Further reading

